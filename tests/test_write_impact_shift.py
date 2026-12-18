from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from diptrace_mcp.write_limits import write_impact
from diptrace_mcp.xml_document import DipTraceDocument

FIXTURE = Path(__file__).parent / "fixtures" / "pcb.xml"


def _document(root: ET.Element) -> DipTraceDocument:
    return DipTraceDocument.from_bytes(Path("board.dipxml"), ET.tostring(root))


def _board(parts: int) -> ET.Element:
    root = ET.fromstring(FIXTURE.read_bytes())
    components = root.find("./Board/Components")
    assert components is not None
    for number in range(parts):  # many later siblings of the first component
        attributes = {"Id": str(1000 + number), "X": "1", "Y": "1"}
        extra = ET.SubElement(components, "Component", attributes)
        ET.SubElement(extra, "RefDes").text = f"X{number}"
    return root


def test_a_removed_sibling_does_not_charge_the_ones_it_shifts() -> None:
    before = _board(600)
    after = _board(600)
    components = after.find("./Board/Components")
    assert components is not None
    first = components[0]
    gone = sum(1 for _ in first.iter())
    components.remove(first)
    impact = write_impact(_document(before), _document(after))
    # the removed component's own elements, not the 600 components after it
    assert gone <= impact.structural_element_count < gone + 10


def test_a_reorder_of_the_siblings_that_stay_is_charged() -> None:
    before = _board(600)
    after = _board(600)
    components = after.find("./Board/Components")
    assert components is not None
    last = components[-1]
    components.remove(last)
    components.insert(0, last)
    impact = write_impact(_document(before), _document(after))
    assert impact.structural_element_count >= 600


def test_pairs_renumbered_after_a_removed_one_are_charged_once_each() -> None:
    def board() -> ET.Element:
        root = ET.fromstring(FIXTURE.read_bytes())
        board_element = root.find("./Board")
        assert board_element is not None
        pairs = board_element.find("./DifferentialPairs")
        if pairs is None:
            pairs = ET.SubElement(board_element, "DifferentialPairs")
        for old in list(pairs):
            pairs.remove(old)
        for number in range(40):
            pair = ET.SubElement(
                pairs,
                "DifferentialPair",
                {"Id": str(number), "PosNet": str(2 * number), "NegNet": str(2 * number + 1)},
            )
            segments = ET.SubElement(pair, "Segments")
            for point in range(30):
                ET.SubElement(segments, "Segment", {"Id": str(point)})
        return root

    before = board()
    after = board()
    pairs = after.find("./Board/DifferentialPairs")
    assert pairs is not None
    pairs.remove(pairs[0])
    for number, pair in enumerate(pairs):
        pair.set("Id", str(number))
    impact = write_impact(_document(before), _document(after))
    # the pair that went (32 elements) and the Id of the 39 that stay, not their 1200 segments
    assert impact.structural_element_count < 100


def test_traces_renumbered_after_a_removed_one_are_charged_once_each() -> None:
    def board() -> ET.Element:
        root = ET.fromstring(FIXTURE.read_bytes())
        net = root.find("./Board/Nets/Net")
        assert net is not None
        traces = net.find("./Traces")
        if traces is None:
            traces = ET.SubElement(net, "Traces")
        for old in list(traces):
            traces.remove(old)
        for number in range(40):
            points = ET.SubElement(ET.SubElement(traces, "Trace", {"Id": str(number)}), "Points")
            for point in range(30):
                ET.SubElement(
                    points,
                    "Point",
                    {"Id": str(point), "X": str(number), "Y": str(point), "Lay": "0"},
                )
        return root

    before = board()
    after = board()
    traces = after.find("./Board/Nets/Net/Traces")
    assert traces is not None
    traces.remove(traces[0])
    for number, trace in enumerate(traces):
        trace.set("Id", str(number))
    impact = write_impact(_document(before), _document(after))
    # the trace that went (32 elements) and the Id of the 39 that stay, not their 1170 points
    assert impact.structural_element_count < 100
