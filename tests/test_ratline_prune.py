"""A ratline goes when its pads are joined by two traces that meet at a free point."""
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from diptrace_mcp.routing_compiler import _prune_satisfied_ratlines


def _board(second_start: str) -> ET.Element:
    return ET.fromstring(f"""<Board><Nets><Net Id="1"><Pads>
<Item Comp="1" Pad="1"/><Item Comp="2" Pad="1"/></Pads>
<Traces>
<Trace Connected1="Pad" Object1="1" SubObject1="1" Connected2="Free" Object2="-1" SubObject2="-1">
<Points><Point X="0" Y="0"/><Point X="5.0000" Y="1"/></Points></Trace>
<Trace Connected1="Free" Object1="-1" SubObject1="-1" Connected2="Pad" Object2="2" SubObject2="1">
<Points><Point X="{second_start}" Y="1"/><Point X="9" Y="9"/></Points></Trace>
</Traces></Net></Nets>
<Ratlines><Ratline Id="0" Comp1="1" Pad1="1" Comp2="2" Pad2="1"/></Ratlines></Board>""")


def test_traces_meeting_at_a_point_satisfy_the_ratline() -> None:
    board = _board("5")
    assert _prune_satisfied_ratlines(SimpleNamespace(container=board))[0] == 1
    assert not board.findall("./Ratlines/Ratline")


def test_traces_that_do_not_meet_keep_the_ratline() -> None:
    board = _board("6")
    assert _prune_satisfied_ratlines(SimpleNamespace(container=board))[0] == 0
    assert len(board.findall("./Ratlines/Ratline")) == 1
