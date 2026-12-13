#!/usr/bin/env python3
"""OMEMO test peer for the scenario runner (slixmpp + slixmpp-omemo, no drunk_xmpp).

It sends omemo:2 with SCE (XEP-0420), which slixmpp-omemo 2.1 cannot do, so
drunk_xmpp can be tested as the receiver of omemo:2 and of stanzas with both
OMEMO elements. It also decrypts incoming OMEMO messages (drunk_xmpp as the
sender).

The runner starts it for accounts with "peer" (see tests/drunk_scenario.py):
    venv/bin/python tests/omemo_peer.py --jid carol@localhost/carol08 --versions 08
        --password carolpass --state tmp/scenario-state/carol08/keys.json --log-dir <dir>
        --ca-certs tmp/prosody/certs/localhost.crt
    --versions  03 (0.3 only), 08 (omemo:2 only) or dual (both)

JSON lines on stdin and stdout, the request and reply form of
tests/test-drunk-xmpp.py --json (replies only, no event lines):
    {"id": 1, "cmd": "wait", "event": "ready"}   event: ready, omemo_ready, device_id
    {"id": 6, "cmd": "wait", "event": "message", "match": {"body": "hi"}, "timeout": 10}
    {"id": 2, "cmd": "send", "args": ["[flags] <jid> <body>"]}
    {"id": 3, "cmd": "join", "args": ["<room> <nick>"]}
    {"id": 4, "cmd": "sendmuc", "args": ["[flags] <room> <body>"]}
    {"id": 7, "cmd": "session", "args": ["drop|replace|confirm <jid> <device_id>"]}
    {"id": 5, "cmd": "quit"}
flags: --first 2|03, --sce-from <jid>, --sce-to <jid>|none, --drop-keys <jid>|all,
--content state|empty
send and sendmuc send one stanza with the elements the session manager
gives. --first sets the version that a device on both device lists gets:
2 (default) or 03; the elements are in this order too. --sce-from writes
another JID into the SCE <from> (negative test). --sce-to writes a <to>
(1:1 has none by default, like bisat; QXmpp writes one); "none" leaves out
the <to> of a group chat (negative test). --drop-keys removes the keys of
a JID from the omemo:2 element, "all" every <keys> (a broken element;
negative tests). --content state (omemo:2 only) sends a chat state in the
SCE content and no body, also no fallback body (as Kaidan's encrypted chat
states); the <body> argument can be left out. --content empty is the same
with an empty <body/> in the stanza. The reply has msg_id,
elements (short names in stanza order: omemo2, omemo03), omemo2_keys and
omemo03_keys (bare JID -> number of keys in that element), kex_rids (device
IDs with a key exchange: kex="true" in omemo:2, prekey="true" in 0.3) and
errors.
session changes the sessions (all versions of the peer) with one device:
drop deletes them (the next message builds a new one, with kex); replace
builds a new one and sends one empty message with kex (no payload, no body;
library replace_sessions); confirm marks it as confirmed, so the next
messages have no kex (QXmpp sends no kex after its empty key exchange
message).
"message" (OMEMO messages only; match as in the tool, "body~" means
contains) has from, type, id, room, nick, delay, elements, decrypt_failed,
error, version (the element it decrypted: omemo2 or omemo03), device (the
sender device ID), body, and for omemo2 sce_from and sce_to (the JIDs in the
SCE envelope).
"""

import argparse
import asyncio
import json
import logging
import secrets
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import omemo
import oldmemo
import oldmemo.etree
import twomemo
import twomemo.etree
from omemo.storage import Just, Nothing, Storage
from slixmpp import JID, ClientXMPP
from slixmpp.plugins.base import register_plugin

import slixmpp_omemo.xep_0384 as xep_0384_module
from slixmpp_omemo import TrustLevel, XEP_0384

TW = twomemo.twomemo.NAMESPACE
OLD = oldmemo.oldmemo.NAMESPACE
SHORT = {TW: 'omemo2', OLD: 'omemo03'}
VERSIONS = {'03': [OLD], '08': [TW], 'dual': [TW, OLD]}
SCE_NS = 'urn:xmpp:sce:1'
CHATSTATES_NS = 'http://jabber.org/protocol/chatstates'
FALLBACK = 'This message is OMEMO encrypted.'

# OMEMO versions of this process, set from --versions before the plugin loads
NAMESPACES = []

log = logging.getLogger('omemo_peer')


class JsonStorage(Storage):
    """omemo Storage in one JSON file, so the device stays the same across runs."""

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def _save(self):
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)

    async def _load(self, key):
        return Just(self.data[key]) if key in self.data else Nothing()

    async def _store(self, key, value):
        self.data[key] = value
        self._save()

    async def _delete(self, key):
        self.data.pop(key, None)
        self._save()


# slixmpp-omemo always loads both versions: wrap its session manager class
# so that only the versions in NAMESPACES are loaded.
_library_session_manager = xep_0384_module._make_session_manager


def _session_manager_for_versions(xmpp, plugin):
    library_class = _library_session_manager(xmpp, plugin)

    class SessionManagerForVersions(library_class):
        @classmethod
        async def create(cls, backends, *args, **kwargs):
            backends = [b for b in backends if b.namespace in NAMESPACES]
            return await super().create(backends, *args, **kwargs)

        async def update_device_list(self, namespace, bare_jid, device_list):
            # PEP pushes come for both versions; skip a version that is not loaded
            if namespace in NAMESPACES:
                await super().update_device_list(namespace, bare_jid, device_list)

    return SessionManagerForVersions


xep_0384_module._make_session_manager = _session_manager_for_versions


class PeerOmemo(XEP_0384):
    """XEP_0384 with a JSON file storage and blind trust."""

    default_config = {'fallback_message': FALLBACK, 'state_path': None}

    def plugin_init(self):
        self._storage = JsonStorage(Path(self.state_path))
        super().plugin_init()

    @property
    def storage(self):
        return self._storage

    @property
    def _btbv_enabled(self):
        return True

    async def _devices_blindly_trusted(self, blindly_trusted, identifier):
        log.debug('blindly trusted: %s', blindly_trusted)

    async def _prompt_manual_trust(self, manually_trusted, identifier):
        sm = await self.get_session_manager()
        for device in manually_trusted:
            await sm.set_trust(device.bare_jid, device.identity_key, TrustLevel.TRUSTED.value)


register_plugin(PeerOmemo)


def sce_envelope(body: str, from_jid: str, to_jid: str = None) -> bytes:
    """XEP-0420 envelope: body in content, rpad, from; to only for a group chat.

    body None: a chat state <active/> in content instead of a body.
    """
    envelope = ET.Element(f'{{{SCE_NS}}}envelope')
    content = ET.SubElement(envelope, f'{{{SCE_NS}}}content')
    if body is None:
        ET.SubElement(content, f'{{{CHATSTATES_NS}}}active')
    else:
        ET.SubElement(content, '{jabber:client}body').text = body
    ET.SubElement(envelope, f'{{{SCE_NS}}}rpad').text = secrets.token_hex(secrets.randbelow(16) + 1)
    ET.SubElement(envelope, f'{{{SCE_NS}}}from', jid=from_jid)
    if to_jid:
        ET.SubElement(envelope, f'{{{SCE_NS}}}to', jid=to_jid)
    return ET.tostring(envelope, encoding='unicode').encode('utf-8')


def parse_line(line: str):
    """Leading "--flag value" pairs, then the target JID and the body."""
    flags = {}
    rest = line.strip()
    while rest.startswith('--'):
        parts = rest.split(None, 2) + ['', '']
        flags[parts[0][2:]] = parts[1]
        rest = parts[2]
    target, _, body = rest.partition(' ')
    unknown = set(flags) - {'first', 'sce-from', 'sce-to', 'drop-keys', 'content'}
    if unknown:
        raise ValueError(f'unknown flags: {sorted(unknown)}')
    if flags.get('first', '2') not in ('2', '03'):
        raise ValueError('--first takes 2 or 03')
    if flags.get('content', 'state') not in ('state', 'empty'):
        raise ValueError('--content takes state or empty')
    if not target or not (body or 'content' in flags):
        raise ValueError('want: [flags] <jid> <body>')
    return flags, target, body


class Peer(ClientXMPP):
    def __init__(self, jid, password, state_path):
        super().__init__(jid, password)
        self.use_message_ids = True
        for name in ('xep_0030', 'xep_0045', 'xep_0060', 'xep_0163', 'xep_0280', 'xep_0334'):
            self.register_plugin(name)
        self.register_plugin('xep_0384', {'state_path': state_path})
        self.add_event_handler('session_start', self.on_start)
        self.add_event_handler('failed_auth', self.on_failed_auth)
        self.add_event_handler('message', self.on_message)
        self.started = asyncio.get_running_loop().create_future()
        self.events = []       # "message" events not yet taken by a wait
        self.changed = asyncio.Event()

    async def on_start(self, _event):
        self.send_presence()
        await self.get_roster()
        sm = await self.plugin['xep_0384'].get_session_manager()
        own, _ = await sm.get_own_device_information()
        if not self.started.done():
            self.started.set_result(own.device_id)

    def on_failed_auth(self, _event):
        if not self.started.done():
            self.started.set_exception(RuntimeError('authentication failed'))

    async def on_message(self, msg):
        """Decrypt an incoming OMEMO message and keep it as a "message" event."""
        tags = {f'{{{ns}}}encrypted': SHORT[ns] for ns in (TW, OLD)}
        elements = [tags[child.tag] for child in msg.xml if child.tag in tags]
        if not elements:
            return
        ev = {'event': 'message', 'from': str(msg['from']), 'type': msg['type'],
              'id': msg['id'], 'elements': elements}
        sender = msg['from'].bare
        if msg['type'] == 'groupchat':
            ev.update(room=msg['from'].bare, nick=msg['from'].resource)
            sender = self.plugin['xep_0045'].get_jid_property(
                JID(msg['from'].bare), msg['from'].resource, 'jid')
            sender = JID(sender).bare if sender else None
        if msg['delay']['stamp']:
            ev['delay'] = msg['delay']['stamp'].isoformat()
        try:
            ev.update(await self.decrypt(msg, sender), decrypt_failed=False)
        except Exception as e:  # a failed decrypt is a result here
            log.exception('decrypt failed')
            ev.update(decrypt_failed=True, error=f'{type(e).__name__}: {e}')
        self.events = self.events[-500:] + [{k: v for k, v in ev.items() if v is not None}]
        self.changed.set()
        self.changed = asyncio.Event()

    async def decrypt(self, msg, sender) -> dict:
        """Body of the element that has a key for this device (omemo:2 first)."""
        if not sender:
            raise ValueError('no real JID for the sender')
        sm = await self.plugin['xep_0384'].get_session_manager()
        for ns in (TW, OLD):
            elt = msg.xml.find(f'{{{ns}}}encrypted')
            if elt is None or ns not in NAMESPACES:
                continue
            if ns == TW:
                message = twomemo.etree.parse_message(elt, sender)
            else:
                message = await oldmemo.etree.parse_message(elt, sender, self.boundjid.bare, sm)
            try:
                plaintext, device = (await sm.decrypt(message))[:2]
            except omemo.MessageNotForUs:
                continue
            if ns == OLD or plaintext is None:
                return {'version': SHORT[ns], 'device': device.device_id,
                        'body': plaintext.decode('utf-8') if plaintext else None}
            envelope = ET.fromstring(plaintext)
            body = envelope.find(f'{{{SCE_NS}}}content/{{jabber:client}}body')
            sce = {name: envelope.find(f'{{{SCE_NS}}}{name}') for name in ('from', 'to')}
            return {'version': SHORT[ns], 'device': device.device_id,
                    'body': body.text if body is not None else None,
                    'sce_from': sce['from'].get('jid') if sce['from'] is not None else None,
                    'sce_to': sce['to'].get('jid') if sce['to'] is not None else None}
        raise ValueError('no key for this device')

    async def wait_message(self, match: dict, timeout: float) -> dict:
        """Take the first "message" event that matches (old or new)."""
        def matches(ev):
            for key, want in match.items():
                have = ev.get(key.rstrip('~'))
                if key.endswith('~'):
                    if have is None or str(want) not in str(have):
                        return False
                elif have != want and not (isinstance(want, str) and str(have) == want):
                    return False
            return True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for i, ev in enumerate(self.events):
                if matches(ev):
                    return self.events.pop(i)
            if loop.time() >= deadline:
                raise TimeoutError(f'no message matches {match}')
            try:
                await asyncio.wait_for(self.changed.wait(), deadline - loop.time())
            except asyncio.TimeoutError:
                pass

    async def send_encrypted(self, line: str, groupchat: bool) -> dict:
        """Encrypt one body for a JID or a room and send one stanza."""
        flags, target, body = parse_line(line)
        if 'content' in flags:
            if OLD in NAMESPACES:
                raise ValueError('--content: omemo:2 only')
            body = None
        target = JID(target).bare
        own = self.boundjid.bare
        if groupchat:
            muc = self.plugin['xep_0045']
            real_jids = [muc.get_jid_property(JID(target), n, 'jid') for n in muc.get_roster(JID(target))]
            recipients = {JID(j).bare for j in real_jids if j} - {own}
            if not recipients:
                raise ValueError(f'no other occupants with a real JID in {target}')
        else:
            recipients = {target}
        sm = await self.plugin['xep_0384'].get_session_manager()
        for jid in recipients | {own}:
            for ns in NAMESPACES:
                try:
                    await sm.refresh_device_list(ns, jid)
                except omemo.DeviceListDownloadFailed as e:
                    log.debug('no %s device list for %s: %s', ns, jid, e)
        plaintexts = {}
        if TW in NAMESPACES:
            sce_to = flags.get('sce-to', target if groupchat else None)
            plaintexts[TW] = sce_envelope(body, flags.get('sce-from') or own,
                                          None if sce_to == 'none' else sce_to)
        if OLD in NAMESPACES:
            plaintexts[OLD] = body.encode('utf-8')
        order = [OLD, TW] if flags.get('first') == '03' else [TW, OLD]
        order = [ns for ns in order if ns in NAMESPACES]
        messages, errors = await sm.encrypt(frozenset(recipients), plaintexts,
                                            backend_priority_order=order)
        stanza = self.make_message(mto=target, mtype='groupchat' if groupchat else 'chat',
                                   mbody=FALLBACK if body is not None else None)
        if flags.get('content') == 'empty':
            ET.SubElement(stanza.xml, '{jabber:client}body')
        stanza.enable('store')
        ordered = sorted(messages, key=lambda m: order.index(m.namespace))
        for m in ordered:
            serialize = twomemo.etree.serialize_message if m.namespace == TW else oldmemo.etree.serialize_message
            stanza.append(serialize(m))
        # --drop-keys: those devices get no omemo:2 key (negative test)
        header = stanza.xml.find(f'{{{TW}}}encrypted/{{{TW}}}header')
        if flags.get('drop-keys') and header is not None:
            for keys in header.findall(f'{{{TW}}}keys'):
                if flags['drop-keys'] == 'all' or keys.get('jid') == JID(flags['drop-keys']).bare:
                    header.remove(keys)
        stanza.send()
        reply = {'msg_id': stanza['id'], 'elements': [SHORT[m.namespace] for m in ordered],
                 'kex_rids': sorted(int(k.get('rid')) for ns, attr in ((TW, 'kex'), (OLD, 'prekey'))
                                    for k in stanza.xml.iter(f'{{{ns}}}key')
                                    if k.get(attr) in ('true', '1')),
                 'errors': sorted(f'{type(e).__name__}: {e}' for e in errors)}
        reply.update(await self.key_counts(stanza, sm, recipients | {own}))
        return reply

    async def change_session(self, line: str) -> dict:
        """session drop|replace|confirm <jid> <device_id> (all versions of the peer)."""
        action, jid, device_id = (line.split() + ['', '', ''])[:3]
        if action not in ('drop', 'replace', 'confirm') or not device_id.isdigit():
            raise ValueError('want: session drop|replace|confirm <jid> <device_id>')
        jid, device_id = JID(jid).bare, int(device_id)
        storage = self.plugin['xep_0384'].storage
        if action in ('drop', 'confirm'):
            for ns in NAMESPACES:
                key = f'/{ns}/{jid}/{device_id}'
                if action == 'drop':
                    await storage.delete(f'{key}/double_ratchet')
                else:
                    await storage.store(f'{key}/confirmed', True)
            return {}
        sm = await self.plugin['xep_0384'].get_session_manager()
        device = next((d for d in await sm.get_device_information(jid) if d.device_id == device_id), None)
        if device is None:
            raise ValueError(f'no device {device_id} of {jid}')
        errors = await sm.replace_sessions(device)
        return {'errors': sorted(f'{ns}: {type(e).__name__}: {e}' for ns, e in errors.items())}

    @staticmethod
    async def key_counts(stanza, sm, jids) -> dict:
        """Number of keys per bare JID in each OMEMO element of the stanza."""
        device_jid = {}
        for jid in jids:
            for device in await sm.get_device_information(jid):
                device_jid[device.device_id] = device.bare_jid
        counts = {}
        for ns in (TW, OLD):
            enc = stanza.xml.find(f'{{{ns}}}encrypted')
            if enc is None:
                continue
            per_jid = {}
            for key in enc.iter(f'{{{ns}}}key'):
                jid = device_jid.get(int(key.get('rid')), '?')
                per_jid[jid] = per_jid.get(jid, 0) + 1
            counts[f'{SHORT[ns]}_keys'] = per_jid
        return counts

    async def handle(self, req: dict) -> dict:
        cmd = req.get('cmd')
        line = ' '.join(str(a) for a in req.get('args') or [])
        if cmd == 'wait' and req.get('event') == 'message':
            return {'event': await self.wait_message(req.get('match') or {},
                                                     float(req.get('timeout', 10)))}
        if cmd == 'wait':
            if req.get('event') != 'ready':
                raise ValueError('the peer can only wait for "ready" and "message"')
            device_id = await asyncio.wait_for(asyncio.shield(self.started),
                                               float(req.get('timeout', 60)))
            return {'event': {'event': 'ready', 'jid': self.boundjid.bare,
                              'omemo_ready': True, 'device_id': device_id}}
        await self.started
        if cmd == 'send':
            return await self.send_encrypted(line, groupchat=False)
        if cmd == 'sendmuc':
            return await self.send_encrypted(line, groupchat=True)
        if cmd == 'session':
            return await self.change_session(line)
        if cmd == 'join':
            room, _, nick = line.partition(' ')
            await self.plugin['xep_0045'].join_muc_wait(JID(room), nick.strip(), maxstanzas=0,
                                                        timeout=30)
            return {}
        raise ValueError(f'unknown command {cmd!r}')


def write(obj: dict):
    sys.stdout.write(json.dumps(obj, default=str) + '\n')
    sys.stdout.flush()


async def main() -> int:
    ap = argparse.ArgumentParser(description='OMEMO test peer (JSON lines on stdin and stdout).')
    ap.add_argument('--jid', required=True)
    ap.add_argument('--password', required=True)
    ap.add_argument('--versions', choices=sorted(VERSIONS), required=True)
    ap.add_argument('--state', required=True, help='JSON file with the OMEMO keys')
    ap.add_argument('--log-dir', required=True)
    ap.add_argument('--ca-certs', help='CA file for the server certificate')
    ap.add_argument('--server', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=15222)
    args = ap.parse_args()

    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / 'peer.log', level=logging.DEBUG,
                        format='%(asctime)s %(levelname)s %(name)s %(message)s')
    NAMESPACES.extend(VERSIONS[args.versions])
    Path(args.state).parent.mkdir(parents=True, exist_ok=True)

    xmpp = Peer(args.jid, args.password, args.state)
    if args.ca_certs:
        xmpp.ca_certs = args.ca_certs
    xmpp.connect(args.server, args.port)
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        if not line.strip():
            continue
        try:
            req = json.loads(line)
        except ValueError as e:
            write({'id': None, 'done': True, 'ok': False, 'error': f'bad JSON: {e}'})
            continue
        if req.get('cmd') == 'quit':
            break
        reply = {'id': req.get('id'), 'done': True, 'ok': True, 'error': None}
        try:
            reply.update(await xmpp.handle(req))
        except Exception as e:  # report every failure in the reply, keep running
            log.exception('command failed: %s', req)
            reply.update(ok=False, error=f'{type(e).__name__}: {e}')
        write(reply)
    xmpp.disconnect()
    await asyncio.sleep(0.5)
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
