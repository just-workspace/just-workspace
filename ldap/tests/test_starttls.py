"""실제 Twisted TCP의 TLS 전환을 메모리 전송 계층에서 검증한다."""

import ssl

from cryptography.hazmat.primitives.serialization import Encoding
from ldaptor.protocols import pureber, pureldap
from twisted.internet import _newtls, task
from twisted.internet.ssl import CertificateOptions
from twisted.internet.testing import StringTransport
from twisted.protocols import tls as twisted_tls

from app import server, tls


class MemoryTransport(StringTransport):
    _tlsClientDefault = False
    TLS = False

    def startTLS(self, context):
        _newtls.startTLS(self, context, True, StringTransport)

    def write(self, data):
        if self.TLS:
            self.protocol.write(data)
        else:
            super().write(data)

    def take(self):
        data = self.value()
        self.clear()
        return data


def test_encrypted_whoami_after_start_tls(monkeypatch):
    clock = task.Clock()
    monkeypatch.setattr(twisted_tls, "_get_default_clock", lambda: clock)
    key, cert = tls._self_signed(["localhost"])
    context = CertificateOptions(privateKey=key, certificate=cert)
    client = ssl.create_default_context(cadata=cert.public_bytes(Encoding.DER))
    proto = server.WorkspaceLDAPFactory(tls_context=context).buildProtocol(None)
    transport = MemoryTransport()
    transport.protocol = proto
    proto.makeConnection(transport)
    proto.boundUser = "alice"
    proto.dataReceived(pureldap.LDAPMessage(pureldap.LDAPStartTLSRequest(), id=1).toWire())
    data = transport.take()
    msg, used = pureber.berDecodeObject(proto.berdecoder, data)
    assert used == len(data) and msg.id == 1 and msg.value.resultCode == 0 and transport.TLS

    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    session = client.wrap_bio(incoming, outgoing, server_hostname="localhost")
    for _ in range(10):
        try:
            session.do_handshake()
            break
        except ssl.SSLWantReadError:
            transport.protocol.dataReceived(outgoing.read())
            incoming.write(transport.take())
    assert session.version()
    op = pureldap.LDAPExtendedRequest(server.WHOAMI_OID)
    session.write(pureldap.LDAPMessage(op, id=2).toWire())
    transport.protocol.dataReceived(outgoing.read())
    clock.advance(0)  # Twisted가 한 번에 모아 보내는 짧은 응답을 내보낸다.
    encrypted = transport.take()
    assert encrypted and b"alice" not in encrypted
    incoming.write(encrypted)
    response, _ = pureber.berDecodeObject(proto.berdecoder, session.read())
    assert response.id == 2 and response.value.resultCode == 0
    assert response.value.response.startswith(b"dn:uid=alice,")
