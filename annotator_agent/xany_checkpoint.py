"""Launch X-AnyLabeling with automatic review of the previous assigned image."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace


def mark_saved_annotation_passed(image, sidecar):
    """Update only the review flag of an existing annotation for this image."""
    temporary = None
    try:
        if sidecar.is_symlink():
            return False
        original = sidecar.read_bytes()
        data = json.loads(original)
        if not isinstance(data, dict) or data.get("checked") in (True, "failed"):
            return False
        if not isinstance(data.get("shapes"), list):
            return False
        image_name = data.get("imagePath")
        if image_name is not None and (
            not isinstance(image_name, str)
            or Path(image_name.replace("\\", "/")).name != image.name
        ):
            return False

        data["checked"] = True
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=sidecar.parent, prefix=".review-", suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, indent=2)
        if sidecar.is_symlink() or sidecar.read_bytes() != original:
            return False
        os.replace(temporary, sidecar)
        return True
    except (OSError, ValueError):
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def installed_editor_runner(executable):
    """Use the interpreter that owns the console entry point, when available."""
    launcher = Path(executable)
    if launcher.suffix.lower() == ".exe":
        interpreter = launcher.with_name("python.exe")
        if interpreter.is_file():
            return [str(interpreter)]
        return None
    try:
        with launcher.open("rb") as handle:
            shebang = handle.readline(512).decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    if shebang.startswith("#!"):
        import shlex

        try:
            parts = shlex.split(shebang[2:])
        except ValueError:
            return None
        if parts and Path(parts[0]).name == "env":
            parts = parts[1:]
            if parts and parts[0] == "-S":
                parts = parts[1:]
        if parts and Path(parts[0]).name.lower().startswith("python"):
            return parts
    return None


def install_shape_flag_compatibility(shape_class):
    """Keep auto-annotation metadata outside the editor's boolean label flags."""
    original_load = shape_class.load_from_dict
    original_serialize = shape_class.to_dict

    def load(shape, data, close=True):
        result = original_load(shape, data, close=close)
        flags = shape.flags or {}
        metadata = {
            name: value for name, value in flags.items()
            if name == "auto_annotated" or not isinstance(value, bool)
        }
        shape._annotation_flag_metadata = metadata
        if metadata:
            shape.flags = {name: value for name, value in flags.items() if name not in metadata}
        return result

    def serialize(shape):
        data = original_serialize(shape)
        metadata = getattr(shape, "_annotation_flag_metadata", None)
        if metadata:
            data["flags"] = {**(data.get("flags") or {}), **metadata}
        return data

    shape_class.load_from_dict = load
    shape_class.to_dict = serialize


def install_rectangle_compatibility(label_file_module):
    """Expand legacy rectangles in memory before X-AnyLabeling loads their shapes."""
    decoder = label_file_module.json
    rectangle_from_diagonal = label_file_module.utils.rectangle_from_diagonal

    def load(file):
        data = decoder.load(file)
        filename = getattr(file, "name", None)
        if isinstance(data, dict) and isinstance(filename, (str, os.PathLike)) and Path(filename).name:
            data.setdefault("version", "2.3.0")
            data.setdefault("flags", {})
            if not isinstance(data.get("shapes"), list):
                data["shapes"] = []
            data.setdefault("imagePath", Path(filename).with_suffix(".jpg").name)
            data.setdefault("imageData", None)
            if "description" not in data and (data.get("text") or data.get("label")):
                data["description"] = str(data.get("text") or data.get("label"))
        shapes = data.get("shapes") if isinstance(data, dict) else None
        if isinstance(shapes, list):
            for shape in shapes:
                if not isinstance(shape, dict) or shape.get("shape_type") != "rectangle":
                    continue
                points = shape.get("points")
                if isinstance(points, list) and len(points) == 2 and all(
                    isinstance(point, list) and len(point) == 2 for point in points
                ):
                    shape["points"] = rectangle_from_diagonal(points)
        return data

    class _JsonProxy:
        def load(self, file):
            return load(file)

        def __getattr__(self, name):
            return getattr(decoder, name)

    label_file_module.json = _JsonProxy()


def install_automatic_review(
    widget_class,
    workspace,
    sidecars,
    qt_core,
    *,
    ssd_store=None,
    item_meta=None,
    scope: str = "",
    assignment_id: int = 0,
    rework: bool = False,
    qt_gui=None,
    label_file_cls=None,
):
    original_init = widget_class.__init__
    original_import = widget_class.import_image_folder
    original_load = widget_class.load_file
    original_next = getattr(widget_class, "open_next_image", None)
    original_save = getattr(widget_class, "save_file", None)
    item_meta = item_meta or {}

    def _set_item_green_dot(widget, image_path_str: str, checked: bool) -> None:
        files = widget.file_list_widget
        index = widget.fn_to_index.get(str(image_path_str))
        item = files.item(index) if index is not None else None
        if item is not None and item.text() == str(image_path_str):
            with qt_core.QSignalBlocker(files.model()):
                widget._set_file_item_checked(item, checked)
            files.viewport().update(files.visualItemRect(item))
            widget.update_progress_title()

    def _commit_and_mark_passed(widget, image_path: Path, sidecar: Path, raw_image_str: str) -> bool:
        if ssd_store is not None and image_path in item_meta:
            meta = item_meta[image_path]
            try:
                data = json.loads(sidecar.read_bytes())
                if not isinstance(data, dict):
                    return False
                if not isinstance(data.get("shapes"), list):
                    data["shapes"] = []
                ssd_store.commit_passed_pair(
                    scope,
                    assignment_id,
                    meta["file_id"],
                    meta["relative_path"],
                    image_path,
                    data,
                    rework=rework,
                )
            except (OSError, ValueError) as exc:
                widget.status(f"Could not save pair to SSD ({exc}). Retry with Ctrl+Alt+K.", 7000)
                return False

        if not mark_saved_annotation_passed(image_path, sidecar):
            widget.status("The annotation could not be marked Passed.", 5000)
            return False

        _set_item_green_dot(widget, raw_image_str, True)
        return True

    def bind(widget, *args, **kwargs):
        widget._review_loading_folder = False
        widget._review_loaded_image = None
        widget._review_next_image = {}
        original_init(widget, *args, **kwargs)
        # Ensure X-AnyLabeling auto-saves every edit immediately when navigating with D / A
        try:
            if isinstance(getattr(widget, "_config", None), dict):
                widget._config["auto_save"] = True
            actions = getattr(widget, "actions", None)
            if actions is not None and hasattr(actions, "save_auto"):
                actions.save_auto.setChecked(True)
        except Exception:
            pass
        if qt_gui is not None:
            try:
                shortcut_parent = widget.window() if hasattr(widget, "window") and widget.window() is not None else widget
                widget._review_pass_shortcuts = []
                for seq in ("Ctrl+Alt+K", "Ctrl+Return"):
                    shortcut = qt_gui.QShortcut(qt_gui.QKeySequence(seq), shortcut_parent)
                    shortcut.setContext(qt_core.Qt.ShortcutContext.ApplicationShortcut)
                    shortcut.activated.connect(lambda w=widget: _pass_current_image(w))
                    widget._review_pass_shortcuts.append(shortcut)
            except Exception:
                pass

    def _pass_current_image(widget) -> None:
        if not widget.image_path:
            return
        current = Path(widget.image_path).resolve()
        if current not in sidecars:
            return
        sidecar = sidecars[current]
        if widget.dirty and original_save is not None:
            try:
                original_save(widget)
            except Exception:
                pass
        if not sidecar.is_file():
            widget.status("Save the annotation (Ctrl+S) before marking it Passed.", 5000)
            return
        _commit_and_mark_passed(widget, current, sidecar, str(widget.image_path))

    sidecar_to_image = {sc: img for img, sc in sidecars.items()}
    if label_file_cls is not None and hasattr(label_file_cls, "save"):
        original_lf_save = label_file_cls.save

        def lf_save(lf_self, filename, *args, **kwargs):
            res = original_lf_save(lf_self, filename, *args, **kwargs)
            try:
                sc_path = Path(filename).resolve()
                img_path = sidecar_to_image.get(sc_path)
                if img_path and ssd_store is not None and img_path in item_meta and sc_path.is_file():
                    from annotator_agent.storage import compute_sha256
                    meta = item_meta[img_path]
                    ssd_store.capture_source(scope, assignment_id, meta["file_id"], sc_path.read_bytes())
                    data = json.loads(sc_path.read_bytes())
                    if isinstance(data, dict):
                        cs = compute_sha256(img_path) if img_path.is_file() else None
                        if data.get("checked") is True:
                            data["checked"] = False
                            sc_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                            if hasattr(lf_self, "checked"):
                                lf_self.checked = False
                        ssd_store.save_draft(
                            scope,
                            assignment_id,
                            meta["file_id"],
                            meta["relative_path"],
                            data,
                            image_checksum=cs,
                            rework=rework,
                        )
            except Exception as exc:
                print(f"Draft SSD save warning: {exc}", file=sys.stderr)
            return res

        label_file_cls.save = lf_save

    def save_file(widget, _value=False):
        try:
            result = original_save(widget, _value) if original_save is not None else False
        except TypeError:
            result = original_save(widget) if original_save is not None else False
        if not widget.image_path:
            return result
        current = Path(widget.image_path).resolve()
        sidecar = sidecars.get(current)
        if sidecar and sidecar.is_file() and ssd_store is not None and current in item_meta:
            meta = item_meta[current]
            try:
                ssd_store.capture_source(scope, assignment_id, meta["file_id"], sidecar.read_bytes())
                data = json.loads(sidecar.read_bytes())
                if isinstance(data, dict):
                    from annotator_agent.storage import compute_sha256
                    cs = compute_sha256(current) if current.is_file() else None
                    # If re-edited after passing, mark pending until passed again
                    if data.get("checked") is True:
                        data["checked"] = False
                        sidecar.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                        if getattr(widget, "label_file", None) is not None:
                            with suppress(Exception):
                                widget.label_file.checked = False
                        _set_item_green_dot(widget, str(widget.image_path), False)
                    ssd_store.save_draft(
                        scope,
                        assignment_id,
                        meta["file_id"],
                        meta["relative_path"],
                        data,
                        image_checksum=cs,
                        rework=rework,
                    )
            except Exception as exc:
                print(f"save_file SSD sync warning: {exc}", file=sys.stderr)
        return result

    def import_folder(widget, directory, pattern=None, load=True):
        widget._review_loading_folder = True
        try:
            result = original_import(widget, directory, pattern, load)
        finally:
            widget._review_loading_folder = False
        if not pattern and directory and Path(directory).resolve() == workspace:
            files = widget.file_list_widget
            order = [Path(files.item(i).text()).resolve() for i in range(files.count())]
            widget._review_next_image = {
                image: following for image, following in zip(order, order[1:])
                if image in sidecars and following in sidecars
            }
        return result

    def _force_sync_canvas_to_sidecar(widget, img_path: Path, sidecar: Path) -> None:
        """Ensure disk sidecar matches widget.canvas.shapes if editor save skipped or failed."""
        canvas = getattr(widget, "canvas", None)
        if canvas is None or not hasattr(canvas, "shapes") or not sidecar.is_file():
            return
        try:
            disk_data = json.loads(sidecar.read_bytes())
            if not isinstance(disk_data, dict):
                return
            canvas_shapes = [s.to_dict() for s in canvas.shapes]
            if len(disk_data.get("shapes", [])) != len(canvas_shapes) or widget.dirty:
                disk_data["shapes"] = canvas_shapes
                disk_data["checked"] = False
                sidecar.write_text(json.dumps(disk_data, ensure_ascii=False, indent=2), encoding="utf-8")
                if getattr(widget, "label_file", None) is not None:
                    with suppress(Exception):
                        widget.label_file.checked = False
                if hasattr(widget, "set_clean"):
                    with suppress(Exception):
                        widget.set_clean()
                else:
                    widget.dirty = False
                if ssd_store is not None and img_path in item_meta:
                    from annotator_agent.storage import compute_sha256
                    meta = item_meta[img_path]
                    cs = compute_sha256(img_path) if img_path.is_file() else None
                    ssd_store.save_draft(
                        scope,
                        assignment_id,
                        meta["file_id"],
                        meta["relative_path"],
                        disk_data,
                        image_checksum=cs,
                        rework=rework,
                    )
        except Exception as exc:
            print(f"Force canvas sync warning: {exc}", file=sys.stderr)

    def load(widget, filename=None):
        previous = widget._review_loaded_image
        previous_path = widget.image_path
        if (
            not widget._review_loading_folder and previous is not None
            and previous_path and previous == Path(previous_path).resolve()
        ):
            target_sc = sidecars.get(previous) or previous.with_suffix(".json")
            if widget.dirty:
                try:
                    if original_save is not None:
                        save_file(widget)
                    if widget.dirty and hasattr(widget, "save_labels") and target_sc:
                        if widget.save_labels(str(target_sc)):
                            if hasattr(widget, "set_clean"):
                                widget.set_clean()
                            else:
                                widget.dirty = False
                except Exception as exc:
                    print(f"Auto-save on navigation failed: {exc}", file=sys.stderr)
                    with suppress(Exception):
                        widget.status(f"Auto-save failed: {exc}", 6000)
            if target_sc is not None:
                _force_sync_canvas_to_sidecar(widget, previous, target_sc)
        label = widget.label_file
        eligible = (
            not widget._review_loading_folder and previous is not None
            and previous_path and previous == Path(previous_path).resolve()
            and not widget.dirty and label is not None and label.filename
            and widget._annotation_checked() in (False, None)
        )
        result = original_load(widget, filename)
        if not result:
            return result
        current = Path(widget.image_path).resolve() if widget.image_path else None
        widget._review_loaded_image = current
        if not eligible or current is None or widget._review_next_image.get(previous) != current:
            return result
        sidecar = sidecars[previous]
        if Path(label.filename).resolve() != sidecar:
            return result
        _commit_and_mark_passed(widget, previous, sidecar, str(previous_path))
        return result

    def open_next_image(widget, _value=False, load=True):
        count = widget.file_list_widget.count() if hasattr(widget, "file_list_widget") else 0
        at_final = False
        if count > 0 and getattr(widget, "filename", None) is not None:
            idx = widget.fn_to_index.get(str(widget.filename))
            if idx is not None and idx + 1 >= count:
                at_final = True
        if at_final:
            if not widget.may_continue():
                return
            _pass_current_image(widget)
            return
        if original_next is not None:
            return original_next(widget, _value, load)

    widget_class.__init__ = bind
    widget_class.import_image_folder = import_folder
    widget_class.load_file = load
    if original_next is not None:
        widget_class.open_next_image = open_next_image
    if original_save is not None:
        widget_class.save_file = save_file


def assigned_review_items(database, scope, assignment):
    with closing(sqlite3.connect(database)) as conn:
        conn.row_factory = sqlite3.Row
        items = list(conn.execute("""
            SELECT image_id AS file_id, relative_path FROM activity_images
            WHERE scope=? AND assignment_id=? AND allocated=1
        """, (scope, assignment)))
        if not items:
            # Recover downloaded files previously recorded under this account and workspace.
            items = list(conn.execute("""
                SELECT item.file_id, item.relative_path
                FROM local_items AS item
                JOIN review_baselines AS baseline
                    ON baseline.assignment_id=item.assignment_id AND baseline.image_id=item.file_id
                WHERE baseline.scope=? AND item.assignment_id=?
            """, (scope, assignment)))
    return items


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--assignment", type=int, required=True)
    parser.add_argument("--rework", action="store_true")
    parser.add_argument("--editor", required=True)
    parser.add_argument("editor_arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from annotator_agent.activity import mapped_images

    editor_args = args.editor_arguments
    if editor_args and editor_args[0] == "--":
        editor_args = editor_args[1:]
    try:
        from anylabeling.app import main as editor_main
    except ImportError as exc:
        print(f"Cannot start X-AnyLabeling automatic review: {exc}. Run python -m annotator_agent.doctor.", file=sys.stderr)
        return 1

    try:
        from PyQt6 import QtCore, QtGui
        from anylabeling.views.labeling import label_file
        from anylabeling.views.labeling.label_widget import LabelingWidget
        from anylabeling.views.labeling.shape import Shape
        from annotator_agent.storage import SsdArchiveStore

        install_shape_flag_compatibility(Shape)
        install_rectangle_compatibility(label_file)

        items = assigned_review_items(args.database, args.scope, args.assignment)
        workspace = args.workspace.resolve()
        mapped = list(mapped_images(workspace, items))
        sidecars = {
            image.resolve(): sidecar.resolve()
            for _, image, sidecar in mapped
        }
        item_meta = {
            image.resolve(): {"file_id": item["file_id"], "relative_path": item["relative_path"]}
            for item, image, _ in mapped
        }
        ssd_store = None
        if args.archive is not None:
            archive_root = args.archive.resolve().parent.parent.parent
            ssd_store = SsdArchiveStore(args.database, archive_root)
        install_automatic_review(
            LabelingWidget,
            workspace,
            sidecars,
            QtCore,
            ssd_store=ssd_store,
            item_meta=item_meta,
            scope=args.scope,
            assignment_id=args.assignment,
            rework=args.rework,
            qt_gui=QtGui,
            label_file_cls=getattr(label_file, "LabelFile", None),
        )
    except (ImportError, AttributeError, sqlite3.Error) as exc:
        print(f"X-AnyLabeling automatic review unavailable: {exc}", file=sys.stderr)
        return 1
    sys.argv = ["xanylabeling", *editor_args]
    return editor_main()


if __name__ == "__main__":
    sys.exit(main())
