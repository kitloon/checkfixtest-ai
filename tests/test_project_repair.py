from backend import codex_cli, project_repair


def test_proposed_patch_is_evidence_scoped_and_leaves_source_unchanged(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    file = root / "button.py"
    file.write_text('label = "Old button"\n', encoding="utf-8")
    evidence = {"report": {"description": "The button still shows Old button."},
                "browser": {"outcome": "reproduced", "stale": False, "http_errors": [], "visible_alerts": []}}
    conclusion = {"correction_prompt": "Update button.py:1."}

    def propose(payload, instructions, schema):
        assert set(payload["files"]) == {"button.py"}
        return schema.model_validate({"note": "Update the label.", "edits": [
            {"path": "button.py", "before": "Old button", "after": "New button"}]})

    monkeypatch.setattr(codex_cli, "call_typed", propose)
    note, patch = project_repair.prepare(str(root), evidence, conclusion, {})
    assert note == "Update the label." and 'label = "New button"' in patch
    assert file.read_text(encoding="utf-8") == 'label = "Old button"\n'
    evidence["browser"]["outcome"] = "inconclusive"
    assert project_repair.prepare(str(root), evidence, conclusion, {})[1] == ""
