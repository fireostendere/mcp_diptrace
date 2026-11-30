# ATtiny85 Arduino-like board (example)

An example of a board built through the DipTrace MCP server: an ATtiny85 with a
CP2102 USB-UART and a TPS63802 buck-boost to +3.3 V.

- `attiny85-arduino-clone.dchxml` — the schematic: `USB_POWER`, `USB_UART`,
  `MCU_ISP`, `IO` and the documentary `SYSTEM_OVERVIEW` sheet.
- `attiny85-arduino-clone-pcb.dipxml` — the routed two-layer board.
- `media/` — the board and the recording of its routing, net by net.

It is an example, not a maintained hardware project, and the tests use its board
as a fixture.
