"""Launch a managed X-AnyLabeling review with a keyboard range checkpoint."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace


def read_sidecar(sidecar):
    try:
        data = json.loads(sidecar.read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def passed_prefix(order, current, sidecars):
    """Mark saved, non-failed annotations in the original prefix before current."""
    marked = []
    skipped = 0
    for image in order[:order.index(current)]:
        sidecar = sidecars.get(image)
        try:
            original = sidecar.read_bytes() if sidecar and not sidecar.is_symlink() else b""
            data = json.loads(original)
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            data = None
        image_name = data.get("imagePath") if data else None
        if (
            data is None or data.get("checked") == "failed"
            or not isinstance(data.get("shapes"), list)
            or (image_name is not None and (
                not isinstance(image_name, str)
                or Path(image_name.replace("\\", "/")).name != image.name
            ))
        ):
            skipped += 1
            continue
        if data.get("checked") is True:
            continue
        temporary = None
        try:
            data["checked"] = True
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=sidecar.parent, prefix=".review-", suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, ensure_ascii=False, indent=2)
            if sidecar.is_symlink() or sidecar.read_bytes() != original:
                skipped += 1
                continue
            os.replace(temporary, sidecar)
            marked.append(image)
        except OSError:
            skipped += 1
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return marked, skipped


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
            data["flags"] = {**(data["flags"] or {}), **metadata}
        return data

    shape_class.load_from_dict = load
    shape_class.to_dict = serialize


def install_rectangle_compatibility(label_file_module):
    """Expand legacy rectangles in memory before X-AnyLabeling loads their shapes."""
    decoder = label_file_module.json
    rectangle_from_diagonal = label_file_module.utils.rectangle_from_diagonal

    def load(file):
        data = decoder.load(file)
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

    # The pinned editor uses json.load and json.dump in this module. Leave the
    # shared json module and the editor's own saving code alone.
    label_file_module.json = SimpleNamespace(load=load, dump=decoder.dump)


def install_checkpoint(widget_class, workspace, sidecars, qt_gui, qt_core):
    original_init = widget_class.__init__
    original_import = widget_class.import_image_folder

    def snapshot(widget, directory, pattern=None, load=True):
        result = original_import(widget, directory, pattern, load)
        if (
            pattern or not directory or Path(directory).resolve() != workspace
            or getattr(widget, "_review_checkpoint_order", ())
        ):
            return result
        order = tuple(
            Path(widget.file_list_widget.item(index).text()).resolve()
            for index in range(widget.file_list_widget.count())
        )
        widget._review_checkpoint_order = tuple(image for image in order if image in sidecars)
        return result

    def checkpoint(widget):
        filename = widget.image_path or widget.filename
        if not filename or widget.image.isNull():
            return
        current = Path(filename).resolve()
        order = getattr(widget, "_review_checkpoint_order", ())
        if current not in order:
            widget.set_annotation_checked(True)
            return
        sidecar = sidecars[current]
        if sidecar.is_symlink() or Path(widget.get_label_file()).resolve() != sidecar:
            widget.status("Open the assigned image with its original annotation location to use a checkpoint.", 5000)
            return

        previous = widget._annotation_checked()
        saved = read_sidecar(sidecar)
        if previous == "failed" or (saved and saved.get("checked") == "failed"):
            widget.status("This image is marked Check Failed. Resolve it before using a checkpoint here.", 5000)
            return

        if not saved or saved.get("checked") is not True or widget.dirty:
            widget.other_data["checked"] = True
            if not widget.save_labels(str(sidecar)):
                widget.other_data["checked"] = previous
                widget._sync_annotation_checked_state()
                return
            widget.set_clean()
            widget._sync_annotation_checked_state()

        marked, skipped = passed_prefix(order, current, sidecars)
        newly_marked = set(marked)
        for index in range(widget.file_list_widget.count()):
            item = widget.file_list_widget.item(index)
            if Path(item.text()).resolve() in newly_marked:
                widget._set_file_item_checked(item, True)
        widget.update_progress_title()
        count = len(marked) + int(not saved or saved.get("checked") is not True)
        message = f"Review checkpoint at image {order.index(current) + 1}. Newly marked: {count}."
        if skipped:
            message += f" Left unchecked or failed: {skipped}."
        widget.status(message, 6000)

    def bind(widget, *args, **kwargs):
        original_init(widget, *args, **kwargs)
        action = getattr(widget.actions, "toggle_annotation_checked", None)
        if action is None:
            return
        keys = action.shortcuts()
        if not keys:
            return
        action.setShortcuts([])
        shortcut = qt_gui.QShortcut(keys[0], widget)
        shortcut.setKeys(keys)
        shortcut.setContext(qt_core.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.setAutoRepeat(False)
        shortcut.activated.connect(lambda: checkpoint(widget))
        widget._review_checkpoint_shortcut = shortcut

    widget_class.import_image_folder = snapshot
    widget_class.__init__ = bind


def checkpoint_items(database, scope, assignment):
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
    parser.add_argument("--scope", required=True)
    parser.add_argument("--assignment", type=int, required=True)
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
        print(f"Starting X-AnyLabeling without checkpoint support: {exc}", file=sys.stderr)
        os.execv(args.editor, [args.editor, *editor_args])

    try:
        from PyQt6 import QtCore, QtGui
        from anylabeling.views.labeling import label_file
        from anylabeling.views.labeling.label_widget import LabelingWidget
        from anylabeling.views.labeling.shape import Shape

        install_shape_flag_compatibility(Shape)
        install_rectangle_compatibility(label_file)

        items = checkpoint_items(args.database, args.scope, args.assignment)
        workspace = args.workspace.resolve()
        sidecars = {
            image.resolve(): sidecar.resolve()
            for _, image, sidecar in mapped_images(workspace, items)
        }
        install_checkpoint(LabelingWidget, workspace, sidecars, QtGui, QtCore)
    except (ImportError, AttributeError, sqlite3.Error) as exc:
        print(f"X-AnyLabeling range checkpoint unavailable: {exc}", file=sys.stderr)
    sys.argv = ["xanylabeling", *editor_args]
    return editor_main()


if __name__ == "__main__":
    sys.exit(main())
