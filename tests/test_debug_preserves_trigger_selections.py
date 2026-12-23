from pathlib import Path

JS = Path("flask_app/static/js/solartrigger.js").read_text()


def test_debug_does_not_replace_normal_circumstances_selection():
    source = JS.split("function restoreOperatorSelection()", 1)[1].split("function triggerSelectionChanged()", 1)[0]
    assert "if (prepared.mode === 'debug' && field === 'circumstances_file') continue;" in source


def test_debug_reads_normal_photo_and_exposure_without_mutating_selects():
    source = JS.split("function operatorSelection()", 1)[1].split("function operatorSelectionMatches()", 1)[0]
    assert "const selected = selectedTriggerInputs();" in source
    assert "selected.circumstances_file = '';" in source
    assert ".value =" not in source
