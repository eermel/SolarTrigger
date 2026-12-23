from html.parser import HTMLParser
from pathlib import Path


INDEX = (
    Path(__file__).resolve().parents[1] / "flask_app" / "templates" / "index.html"
).read_text(encoding="utf-8")


class _CameraRigsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_camera_page = False
        self.in_rigs_section = False
        self._camera_page_depth = 0
        self._section_depth = 0
        self._current_column = None
        self.columns = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = attributes.get("class", "").split()

        if tag == "div" and attributes.get("id") == "page-3":
            self.in_camera_page = True
            self._camera_page_depth = 1
        elif tag == "div" and self.in_camera_page:
            self._camera_page_depth += 1

        if (
            tag == "section"
            and self.in_camera_page
            and "camera-rigs-section" in classes
        ):
            self.in_rigs_section = True
            self._section_depth = 1
        elif self.in_rigs_section:
            self._section_depth += 1

        if self.in_rigs_section and tag == "div" and "cam-rig-column" in classes:
            self._current_column = {
                "id": attributes.get("id"),
                "rig_id": attributes.get("data-rig-id"),
                "classes": set(),
                "buttons": [],
                "text": [],
            }
            self.columns.append(self._current_column)
        elif self._current_column is not None:
            self._current_column["classes"].update(classes)
            if tag == "button":
                self._current_column["buttons"].append([])

    def handle_endtag(self, tag):
        if self.in_rigs_section:
            self._section_depth -= 1
            if self._section_depth == 0:
                self.in_rigs_section = False
                self._current_column = None

        if tag == "div" and self.in_camera_page:
            self._camera_page_depth -= 1
            if self._camera_page_depth == 0:
                self.in_camera_page = False

    def handle_data(self, data):
        if self._current_column is None:
            return
        text = " ".join(data.split())
        if not text:
            return
        self._current_column["text"].append(text)
        if self._current_column["buttons"]:
            self._current_column["buttons"][-1].append(text)


def test_camera_page_contains_four_complete_rig_columns():
    parser = _CameraRigsParser()
    parser.feed(INDEX)

    assert len(parser.columns) == 4
    for rig_id, column in enumerate(parser.columns, start=1):
        assert column["id"] == f"cam-rig-column-{rig_id}"
        assert column["rig_id"] == str(rig_id)
        assert [" ".join(parts) for parts in column["buttons"]] == [
            "Read information",
            "Test photo",
            "Apply Eclipse Settings",
            "Synchronize time",
        ]
        assert {
            "cam-rig-name",
            "cam-rig-vendor",
            "cam-rig-model",
            "cam-rig-battery",
            "cam-rig-last-read",
            "sony-settings-table",
            "cam-rig-actions",
        } <= column["classes"]
        text = " ".join(column["text"])
        assert f"RIG {rig_id}" in text
        assert "Alias:" in text
        assert "Vendor:" in text
        assert "Model:" in text
        assert "Battery:" in text
        assert "Last update:" in text


def test_camera_page_has_rig_selector_and_table_headers():
    page = INDEX.split('id="page-3"', 1)[1].split('<!-- /page-3', 1)[0]
    for rig_id in range(1, 5):
        assert f'id="camera-rig-{rig_id}"' in page
        assert f'aria-controls="cam-rig-column-{rig_id}"' in page
        assert f'onclick="selectCameraRig({rig_id})"' in page
    assert page.count('scope="col">Parameter') == 4
    assert page.count('scope="col">Current') == 4
    assert page.count('scope="col">Eclipse default') == 4
    assert page.count('scope="col">Status') == 4
    assert 'grid-template-columns:repeat(4' not in page


def test_camera_action_grid_preserves_button_dimensions_when_result_appears():
    css = (Path(__file__).resolve().parents[1] / "flask_app/static/css/solartrigger.css").read_text()
    action_grid = css.split(".cam-rig-actions {", 1)[1].split("}", 1)[0]
    assert "repeat(4, minmax(0, 1fr))" in action_grid
    assert "auto-fit" not in action_grid
    usb = css.split(".cam-rig-actions:has(> .sony-apply-settings[hidden]) {", 1)[1].split("}", 1)[0]
    assert "repeat(3, minmax(0, 1fr))" in usb
    assert ".cam-rig-maintenance-result { grid-column: 1 / -1; }" in css
    pressed = css.split(".cam-rig-actions > .cam-rig-button:active,", 1)[1].split("}", 1)[0]
    assert "transform: none;" in pressed
    mobile = css.split("@media (max-width: 480px)", 1)[1]
    assert ".cam-rig-actions:has(> .sony-apply-settings[hidden])" in mobile
    assert "repeat(2, minmax(0, 1fr))" in mobile


def test_camera_metadata_has_same_visible_fields_for_every_transport():
    import re
    expected = ['Alias:', 'Vendor:', 'Model:', 'Battery:', 'Memory card:',
                'Connection:', 'Camera status:', 'IP address:', 'Power source:',
                'Last GPS time sync:', 'Last update:']
    for rig_id in range(1, 5):
        start = INDEX.index(f'id="cam-rig-column-{rig_id}"')
        end = INDEX.index('class="sony-camera-settings"', start)
        panel = INDEX[start:end]
        assert re.findall(r'class="cam-rig-meta-label">([^<]+)</span>', panel) == expected
        assert 'sony-camera-meta' not in panel
        assert not re.search(r'class="cam-rig-meta-row[^\"]*"[^>]*\bhidden\b', panel)
