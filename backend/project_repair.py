"""Prepare a reviewable patch from a confirmed browser issue."""
import ast
import difflib
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field

from . import codex_cli, source_context
from .codex_reviews import sanitize


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=500)
    before: str = Field(min_length=1, max_length=4000)
    after: str = Field(max_length=6000)


class Repair(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    note: str = Field(min_length=1, max_length=500)
    edits: list[Edit] = Field(max_length=3)


def prepare(root, evidence, conclusion, credentials, *, runner=codex_cli):
    folder = source_context.source_folder(root)
    if str(folder) != root:
        return "The selected source folder changed.", ""
    browser = evidence["browser"]
    if browser["stale"] or browser["outcome"] != "reproduced":
        return "A fresh browser reproduction is required for a code patch.", ""
    references = source_context.locate(root, [evidence["report"]], browser["http_errors"], browser["visible_alerts"])
    paths = dict.fromkeys([ref["path"] for ref in references] + re.findall(
        r"(?<![\w/])((?:[\w.-]+/)*[\w.-]+\.[a-zA-Z]{1,7}):\d+", conclusion.get("correction_prompt", "")))
    originals = {}
    for path in list(paths)[:8]:
        code = source_context.read_source(folder, path)
        if code and len(code) <= 16_000 and sanitize(code, credentials) == code:
            originals[path] = code
    if not originals:
        return "No verified source file was available for a patch.", ""
    proposal = runner.call_typed(
        {"report": evidence["report"], "browser": browser, "conclusion": conclusion, "files": originals},
        "Prepare a small code fix for the product behavior reproduced in the browser. Use only the supplied "
        "files and give exact, unique before text and replacement text. Keep edits within the affected UI "
        "or handler. Return no edits if evidence does not identify a safe, localized change. Do not change "
        "authorization, secrets, infrastructure, tests or dependencies.", Repair)
    if not proposal.edits:
        return sanitize(proposal.note, credentials), ""
    updated = dict(originals)
    for edit in proposal.edits:
        code = updated.get(edit.path)
        if (not code or code.count(edit.before) != 1 or edit.before == edit.after
                or sanitize(edit.after, credentials) != edit.after):
            return "The proposed change did not match the current source.", ""
        updated[edit.path] = code.replace(edit.before, edit.after, 1)
    patch = []
    with TemporaryDirectory(prefix="qa-pilot-repair-") as directory:
        for path, original in originals.items():
            changed = updated[path]
            if changed == original:
                continue
            if not changed.strip() or source_context.read_source(folder, path) != original:
                return "The source changed or the patch removed the entire file.", ""
            if Path(path).suffix == ".py":
                try:
                    ast.parse(changed)
                except SyntaxError:
                    return "The proposed Python change failed the syntax check.", ""
            destination = Path(directory) / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(changed, encoding="utf-8")
            patch.extend(difflib.unified_diff(original.splitlines(), changed.splitlines(),
                                              fromfile="a/" + path, tofile="b/" + path, lineterm=""))
    result = "\n".join(patch) + "\n"
    if len(result) > 24_000 or sanitize(result, credentials) != result:
        return "The generated patch could not be safely displayed.", ""
    return sanitize(proposal.note, credentials), result
