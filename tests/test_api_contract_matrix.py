"""Client request/response checks only. MockTransport prevents network access."""
import json
from pathlib import Path

import httpx
import pytest

from annotator_agent.api_client import AnnotationServerClient

CONTRACTS = json.loads((Path(__file__).parent / 'fixtures/api_contracts.json').read_text())


@pytest.mark.parametrize('contract', CONTRACTS, ids=lambda c: c['name'])
@pytest.mark.parametrize('outcome', ['success', '400', '401', '403', '404', '409', '422', '500', 'timeout'])
def test_contract(contract, outcome, tmp_path):
    observed = []

    def respond(request):
        observed.append(request)
        assert request.method == contract['method']
        assert request.url.path == '/api/v1' + contract['path']
        if contract['name'] != 'login':
            assert request.headers['Authorization'] == 'Bearer fixture-token'
        if outcome == 'timeout':
            raise httpx.ReadTimeout('isolated timeout', request=request)
        status = 200 if outcome == 'success' else int(outcome)
        if contract['response'] is None:
            return httpx.Response(status, content=b'fixture bytes')
        return httpx.Response(status, json=contract['response'] if status == 200 else {'detail': 'fixture rejection'})

    client = AnnotationServerClient('https://fixture.invalid', token='fixture-token')
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        args = list(contract['args'])
        kwargs = {}
        if contract['name'] == 'download_assignment_bundle':
            args.append(tmp_path / 'bundle.zip')
        if contract['name'] == 'sync_annotation_activity':
            kwargs = dict(base_url=client.base_url, token=client.token)
        call = lambda: getattr(client, contract['name'])(*args, **kwargs)
        if outcome != 'success' and contract['name'] not in ('get_datasets', 'get_nas_status'):
            with pytest.raises((RuntimeError, httpx.HTTPError)):
                call()
        else:
            result = call()
            if outcome == 'success':
                if contract['name'] == 'login':
                    assert result == 'fixture-token' and client.token == result
                elif contract['name'] == 'download_assignment_bundle':
                    assert result.read_bytes() == b'fixture bytes'
                elif contract['name'] == 'download_image':
                    assert result == b'fixture bytes'
                else:
                    assert result == contract['response']
            elif contract['name'] == 'get_datasets':
                assert result == []
            else:
                assert result['connected'] is False and result['error']
        assert len(observed) == 1
        if contract['method'] == 'POST' and contract['name'] != 'submit_completion':
            payload = json.loads(observed[0].content)
            if contract['name'] == 'login':
                assert payload == {'username': 'annotator', 'password': 'fixture-password'}
            elif contract['name'] == 'sync_annotation_activity':
                assert payload == {'events': []}
            else:
                assert payload.get('assignment_id', payload.get('active_assignment_id')) == 52
    finally:
        client._client.close()
