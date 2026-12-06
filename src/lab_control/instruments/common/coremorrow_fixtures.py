"""Hex-text bridge for the project's scripted MockTransport fixtures only."""


class HexFixtureTransport:
    def __init__(self, transport):
        self.transport = transport

    def query_frame(self, packet):
        return bytes.fromhex(self.transport.query(packet.hex(" ").upper()).decode("ascii"))

    def write_frame(self, packet):
        self.transport.write(packet.hex(" ").upper())
