#!/usr/bin/env python3
"""
Offline tests for XEP_0384Impl.encrypt_message (drunk_xmpp/client.py).

python-omemo returns a message for an OMEMO version even when every device
of that version failed (no bundle, key exchange): it has no keys. Such a
version must not go into the stanza (an element without keys breaks the
schema, and the receiver drops it).

No network, no PySide6. Fake session manager, fake serializers.

Run with: <venv>/bin/python -m unittest tests/test_omemo_encrypt.py
"""

import sys
import asyncio
import unittest
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from slixmpp.jid import JID
from slixmpp.stanza import Message
from slixmpp.xmlstream import register_stanza_plugin
from slixmpp.plugins.xep_0334.stanza import Store
from slixmpp.plugins.xep_0380.stanza import Encryption

from drunk_xmpp.client import XEP_0384Impl

OLD = 'eu.siacs.conversations.axolotl'
TWO = 'urn:xmpp:omemo:2'
PEER = 'peer@example.net'

# The plugins xep_0334 and xep_0380 do this when they load
register_stanza_plugin(Message, Store)
register_stanza_plugin(Message, Encryption)


def plugin_with(messages, errors=frozenset()):
    """XEP_0384Impl without a stream; encrypt() of its session manager returns messages."""
    plugin = XEP_0384Impl.__new__(XEP_0384Impl)
    plugin.config = {'fallback_message': 'fallback'}
    plugin._muc_reflection_cache = {}
    plugin.xmpp = mock.MagicMock()
    plugin.xmpp.__getitem__.return_value = SimpleNamespace(mechanisms={OLD: 'Legacy OMEMO', TWO: 'OMEMO'})
    plugin.xmpp.boundjid = JID('user@example.org/test')
    session_manager = mock.MagicMock()
    session_manager.encrypt = mock.AsyncMock(return_value=({m: None for m in messages}, errors))
    plugin.get_session_manager = mock.AsyncMock(return_value=session_manager)
    plugin.refresh_device_lists = mock.AsyncMock()
    return plugin


OmemoMessage = namedtuple('OmemoMessage', 'namespace keys')  # hashable, like omemo's Message


def omemo_message(namespace, keys):
    return OmemoMessage(namespace, frozenset(keys))


def serialize(namespace):
    return lambda message: ET.Element(f'{{{namespace}}}encrypted')


def encrypt(plugin):
    stanza = Message()
    stanza['to'] = PEER
    stanza['type'] = 'chat'
    stanza['id'] = 'm1'
    stanza['body'] = 'hello'
    with mock.patch('oldmemo.etree.serialize_message', serialize(OLD)), \
            mock.patch('twomemo.etree.serialize_message', serialize(TWO)):
        return asyncio.run(plugin.encrypt_message(stanza, {JID(PEER)}))


class TestEncryptMessage(unittest.TestCase):

    def test_both_versions(self):
        encrypted, _ = encrypt(plugin_with([omemo_message(TWO, ['k2']), omemo_message(OLD, ['k1'])]))
        tags = [child.tag for child in encrypted.xml if child.tag.endswith('encrypted')]
        self.assertEqual(tags, [f'{{{OLD}}}encrypted', f'{{{TWO}}}encrypted'])
        self.assertEqual(encrypted['id'], 'm1')
        self.assertEqual(encrypted['eme']['namespace'], OLD)

    def test_version_without_keys_left_out(self):
        encrypted, _ = encrypt(plugin_with([omemo_message(OLD, []), omemo_message(TWO, ['k2'])]))
        self.assertIsNone(encrypted.xml.find(f'{{{OLD}}}encrypted'))
        self.assertIsNotNone(encrypted.xml.find(f'{{{TWO}}}encrypted'))
        self.assertEqual(encrypted['eme']['namespace'], TWO)

    def test_no_keys_at_all(self):
        errors = frozenset({'bundle failed'})
        encrypted, got = encrypt(plugin_with([omemo_message(OLD, []), omemo_message(TWO, [])], errors))
        self.assertIsNone(encrypted)
        self.assertEqual(got, errors)


if __name__ == '__main__':
    unittest.main()
