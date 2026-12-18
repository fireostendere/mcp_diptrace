"""lcsc_fetch takes the combined EasyEDA document from the product endpoint, by LCSC code."""

from __future__ import annotations

import json
import subprocess

import pytest

from diptrace_mcp import pipeline

DOC = {
    "result": {
        "title": "PART",
        "dataStr": {"shape": ["P~a", "P~b", "R~x"]},
        "packageDetail": {"title": "PKG-2", "dataStr": {"shape": ["PAD~1", "PAD~2", "TRACK~x"]}},
    }
}


def test_fetch_by_code_uses_product_endpoint(tmp_path, monkeypatch) -> None:
    seen: list[str] = []

    def curl(url: str, browser: bool = True) -> str:
        seen.append(url)
        assert browser != ("easyeda.com/api" in url)  # the API refuses the browser agent
        if "easyeda.com/api/products/C12345/" in url:
            return json.dumps(DOC)
        raise subprocess.CalledProcessError(22, "curl")  # the product page is blocked

    monkeypatch.setattr(pipeline, "_curl", curl)
    got = pipeline.lcsc_fetch("C12345", str(tmp_path))
    assert (got["package"], got["pins"], got["pads"], got["datasheet"]) == ("PKG-2", 2, 2, None)
    assert json.loads((tmp_path / "C12345.json").read_text(encoding="utf-8")) == DOC
    assert "easyeda.com/api/products/C12345/" in seen[0]


def test_fetch_without_package_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline, "_curl", lambda url, browser=True: json.dumps({"result": {"title": "x"}})
    )
    with pytest.raises(ValueError, match="no combined EasyEDA document"):
        pipeline.lcsc_fetch("C12345", str(tmp_path))


def _doc(shapes: list[str]) -> dict:
    detail = {"title": "PKG", "dataStr": {"shape": shapes}}
    return {"result": {"lcsc": {"number": "C1"}, "packageDetail": detail}}


def test_easyeda_footprint_becomes_a_pattern_library(tmp_path) -> None:
    import xml.etree.ElementTree as ET

    src = tmp_path / "C1.json"
    # pad 1 left, pad 2 right and below (EasyEDA's y grows down), turned a quarter; one through pad
    src.write_text(json.dumps(_doc([
        "PAD~RECT~100~100~4~2~1~~1~0~~0~a~0",
        "PAD~RECT~110~110~4~2~1~~2~0~~90~b~0",
        "PAD~ELLIPSE~105~100~6~6~11~~3~2~~0~c~0",
        "TRACK~1~3~~100 95 110 95~t",
    ])), encoding="utf-8")
    out = tmp_path / "lib.xml"
    got = pipeline.easyeda_pattern_library([str(src)], str(out))
    assert got["patterns"][0]["pads"] == 3
    root = ET.parse(out).getroot()
    pads = {p.findtext("Number"): p for p in root.iter("Pad")}
    styles = {s.get("Name"): s for s in root.iter("PadStyle")}
    assert (float(pads["1"].get("X")), float(pads["1"].get("Y"))) == (-1.27, 1.27)
    assert (float(pads["2"].get("X")), float(pads["2"].get("Y"))) == (1.27, -1.27)  # y flipped
    two = styles[pads["2"].get("Style")].find("MainStack")
    assert (float(two.get("Width")), float(two.get("Height"))) == (0.508, 1.016)  # the quarter turn
    three = styles[pads["3"].get("Style")]
    assert (three.get("Type"), float(three.get("Hole"))) == ("Through", 1.016)
    assert root.find("./Patterns/Pattern").get("PatternStyle") == "C1"


def test_easyeda_pad_that_cannot_be_carried_is_refused(tmp_path) -> None:
    from diptrace_mcp.errors import DocumentError

    src = tmp_path / "C1.json"
    src.write_text(json.dumps(_doc(["PAD~RECT~100~100~4~2~1~~1~0~~45~a~0"])), encoding="utf-8")
    with pytest.raises(DocumentError, match="turned 45"):
        pipeline.easyeda_pattern_library([str(src)], str(tmp_path / "lib.xml"))
