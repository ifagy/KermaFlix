"""Integration tests: a real KermaNode on localhost with two simulated graders.

Covers object exchange, gossiping, transaction validation over the network and
persistence of the object database across node restarts.
"""

import asyncio
import json
import os
import tempfile
import unittest

import helpers  # noqa: F401  (sets up the import path)
from helpers import (
    BLOCK_REWARD, EXAMPLE_BLOCK, EXAMPLE_BLOCK_ID, EXAMPLE_CB_H1, EXAMPLE_CB_H1_ID,
    EXAMPLE_COINBASE, EXAMPLE_COINBASE_ID, EXAMPLE_TX, EXAMPLE_TX_ID, GENESIS_CREATED,
    Wallet, coinbase, make_block, mine, spend, unmine,
)
from node import KermaNode
from object_db import ObjectDB
from objects import GENESIS_BLOCK, GENESIS_ID, object_id
from peer_manager import PeerManager

HELLO = {'type': 'hello', 'version': '0.10.0', 'agent': 'unit-test'}


class Grader:
    """A test client connected to the node."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, port):
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        g = cls(reader, writer)
        assert (await g.read())['type'] == 'hello'
        assert (await g.read())['type'] == 'getpeers'
        assert (await g.read())['type'] == 'getchaintip'
        await g.send(HELLO)
        return g

    async def send(self, msg):
        self.writer.write(json.dumps(msg).encode() + b'\n')
        await self.writer.drain()

    async def read(self, timeout=2.0):
        line = await asyncio.wait_for(self.reader.readline(), timeout)
        if not line:
            raise ConnectionError('connection closed')
        return json.loads(line)

    async def read_type(self, msg_type, timeout=2.0):
        """Read messages until one of msg_type arrives (skips e.g. peers replies)."""
        while True:
            msg = await self.read(timeout)
            if msg['type'] == msg_type:
                return msg

    async def expect_silence(self, timeout=0.5):
        """Assert that no message (other than none) arrives within timeout."""
        try:
            msg = await self.read(timeout)
        except asyncio.TimeoutError:
            return
        raise AssertionError(f'unexpected message {msg}')

    async def expect_closed(self, timeout=2.0):
        line = await asyncio.wait_for(self.reader.readline(), timeout)
        assert line == b'', f'expected close, got {line!r}'

    async def is_alive(self):
        """The connection still works: getpeers is answered with peers."""
        await self.send({'type': 'getpeers'})
        return (await self.read_type('peers'))['type'] == 'peers'

    def close(self):
        self.writer.close()


class NodeIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self.tmp.name, 'objects.db')
        self.graders = []
        await self.start_node()

    async def start_node(self):
        self.node = KermaNode(
            host='127.0.0.1',
            port=0,
            peer_manager=PeerManager(storage_path=os.path.join(self.tmp.name, 'peers.json')),
            object_db=ObjectDB(self.db_path),
        )
        await self.node.start_server()
        self.port = self.node.server.sockets[0].getsockname()[1]

    async def stop_node(self):
        for g in self.graders:
            g.close()
        self.graders.clear()
        for h in list(self.node.connections):
            h.close()
        self.node.server.close()
        await asyncio.wait_for(self.node.server.wait_closed(), 5)
        await asyncio.sleep(0.05)
        self.node.object_db.close()

    async def asyncTearDown(self):
        await self.stop_node()
        self.tmp.cleanup()

    async def grader(self):
        g = await Grader.connect(self.port)
        self.graders.append(g)
        # Wait until the node has processed the hello and registered the connection.
        await g.is_alive()
        return g

    # ---------- Object exchange ----------

    async def test_genesis_is_available(self):
        g1 = await self.grader()
        await g1.send({'type': 'getobject', 'objectid': GENESIS_ID})
        msg = await g1.read_type('object')
        self.assertEqual(msg['object'], GENESIS_BLOCK)

    async def test_send_then_request_same_grader(self):
        g1 = await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        await g1.send({'type': 'getobject', 'objectid': EXAMPLE_COINBASE_ID})
        msg = await g1.read_type('object')
        self.assertEqual(msg, {'type': 'object', 'object': EXAMPLE_COINBASE})

    async def test_send_then_request_other_grader(self):
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        await g2.read_type('ihaveobject')
        await g2.send({'type': 'getobject', 'objectid': EXAMPLE_COINBASE_ID})
        msg = await g2.read_type('object')
        self.assertEqual(msg['object'], EXAMPLE_COINBASE)

    async def test_getobject_unknown_object(self):
        g1 = await self.grader()
        await g1.send({'type': 'getobject', 'objectid': 'ee' * 32})
        msg = await g1.read_type('error')
        self.assertEqual(msg['name'], 'UNKNOWN_OBJECT')
        self.assertTrue(msg['msg'])
        self.assertTrue(await g1.is_alive())  # connection stays open

    async def test_ihaveobject_new_object_is_requested(self):
        g1 = await self.grader()
        await g1.send({'type': 'ihaveobject', 'objectid': 'ee' * 32})
        msg = await g1.read_type('getobject')
        self.assertEqual(msg, {'type': 'getobject', 'objectid': 'ee' * 32})

    async def test_ihaveobject_known_object_is_not_requested(self):
        g1 = await self.grader()
        await g1.send({'type': 'ihaveobject', 'objectid': GENESIS_ID})
        await g1.expect_silence()

    async def test_invalid_objectid_closes_connection(self):
        g1 = await self.grader()
        await g1.send({'type': 'getobject', 'objectid': 'XYZ'})
        msg = await g1.read_type('error')
        self.assertEqual(msg['name'], 'INVALID_FORMAT')
        await g1.expect_closed()

    # ---------- Gossiping ----------

    async def test_valid_transaction_is_gossiped(self):
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        msg = await g2.read_type('ihaveobject')
        self.assertEqual(msg, {'type': 'ihaveobject', 'objectid': EXAMPLE_COINBASE_ID})
        await g1.send({'type': 'object', 'object': EXAMPLE_TX})
        msg = await g2.read_type('ihaveobject')
        self.assertEqual(msg['objectid'], EXAMPLE_TX_ID)

    async def test_gossip_reaches_all_peers(self):
        g1, g2, g3 = await self.grader(), await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        for g in (g2, g3):
            self.assertEqual((await g.read_type('ihaveobject'))['objectid'], EXAMPLE_COINBASE_ID)

    async def test_known_object_is_not_gossiped_again(self):
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        await g2.read_type('ihaveobject')
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        await g2.expect_silence()
        self.assertTrue(await g1.is_alive())

    async def test_closed_peer_does_not_break_gossip(self):
        g1, g2, g3 = await self.grader(), await self.grader(), await self.grader()
        g3.close()
        await asyncio.sleep(0.1)
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        self.assertEqual((await g2.read_type('ihaveobject'))['objectid'], EXAMPLE_COINBASE_ID)

    # ---------- Transaction validation over the network ----------

    async def _expect_rejected(self, tx, error_name):
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': tx})
        msg = await g1.read_type('error')
        self.assertEqual(msg['name'], error_name, msg)
        await g1.expect_closed()
        await g2.expect_silence()  # not gossiped
        self.assertFalse(self.node.object_db.has(object_id(tx)))
        g2.close()

    async def _store(self, *objs):
        for obj in objs:
            self.node.object_db.put(obj)

    async def test_invalid_signature_rejected(self):
        await self._store(EXAMPLE_COINBASE)
        tx = json.loads(json.dumps(EXAMPLE_TX))
        tx['outputs'][0]['value'] = 11
        tx['outputs'][1]['value'] = 49999999999989
        await self._expect_rejected(tx, 'INVALID_TX_SIGNATURE')

    async def test_conservation_violation_rejected(self):
        alice, bob = Wallet(), Wallet()
        cb = coinbase(alice.pubkey, 100)
        await self._store(cb)
        await self._expect_rejected(
            spend([(object_id(cb), 0, alice)], [(bob.pubkey, 101)]), 'INVALID_TX_CONSERVATION'
        )

    async def test_double_input_rejected(self):
        alice = Wallet()
        cb = coinbase(alice.pubkey, 100)
        await self._store(cb)
        await self._expect_rejected(
            spend([(object_id(cb), 0, alice)] * 2, [(alice.pubkey, 1)]), 'INVALID_TX_CONSERVATION'
        )

    async def test_invalid_outpoint_index_rejected(self):
        alice = Wallet()
        cb = coinbase(alice.pubkey, 100)
        await self._store(cb)
        await self._expect_rejected(
            spend([(object_id(cb), 5, alice)], [(alice.pubkey, 1)]), 'INVALID_TX_OUTPOINT'
        )

    async def test_outpoint_to_block_rejected(self):
        alice = Wallet()
        await self._expect_rejected(
            spend([(GENESIS_ID, 0, alice)], [(alice.pubkey, 1)]), 'INVALID_FORMAT'
        )

    async def test_malformed_transactions_rejected(self):
        bad_txs = [
            {'type': 'transaction', 'outputs': []},  # no inputs, no height
            {'type': 'transaction', 'inputs': [], 'outputs': []},
            {'type': 'transaction', 'height': 0, 'outputs': [{'pubkey': 'ab' * 32, 'value': -1}]},
            {'type': 'transaction', 'height': 0, 'outputs': [{'pubkey': 'xx', 'value': 1}]},
            {'type': 'transaction', 'height': 0, 'outputs': [], 'extra': 1},
            {'type': 'transaction', 'height': 'zero', 'outputs': []},
        ]
        for tx in bad_txs:
            with self.subTest(tx=tx):
                await self._expect_rejected(tx, 'INVALID_FORMAT')

    async def test_unknown_object_type_rejected(self):
        await self._expect_rejected({'type': 'banana'}, 'INVALID_FORMAT')

    async def test_unknown_outpoint_is_fetched_then_unfindable(self):
        import connection
        old_timeout = connection.FETCH_TIMEOUT
        connection.FETCH_TIMEOUT = 0.3
        try:
            alice = Wallet()
            tx = spend([('ee' * 32, 0, alice)], [(alice.pubkey, 1)])
            g1, g2 = await self.grader(), await self.grader()
            await g1.send({'type': 'object', 'object': tx})
            self.assertEqual((await g2.read_type('getobject'))['objectid'], 'ee' * 32)
            msg = await g1.read_type('error')
            self.assertEqual(msg['name'], 'UNFINDABLE_OBJECT')
            self.assertTrue(await g1.is_alive())
            await g2.expect_silence()
            self.assertFalse(self.node.object_db.has(object_id(tx)))
        finally:
            connection.FETCH_TIMEOUT = old_timeout

    async def test_unknown_outpoint_is_fetched_then_validated(self):
        alice, bob = Wallet(), Wallet()
        cb = coinbase(alice.pubkey, 100)
        tx = spend([(object_id(cb), 0, alice)], [(bob.pubkey, 60)])
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': tx})
        self.assertEqual((await g1.read_type('getobject'))['objectid'], object_id(cb))
        await g1.send({'type': 'object', 'object': cb})
        got = {(await g2.read_type('ihaveobject'))['objectid'] for _ in range(2)}
        self.assertEqual(got, {object_id(cb), object_id(tx)})

    async def test_spend_chain_is_accepted_and_gossiped(self):
        alice, bob = Wallet(), Wallet()
        cb = coinbase(alice.pubkey, 100)
        tx1 = spend([(object_id(cb), 0, alice)], [(bob.pubkey, 70), (alice.pubkey, 30)])
        tx2 = spend([(object_id(tx1), 0, bob)], [(alice.pubkey, 70)])
        g1, g2 = await self.grader(), await self.grader()
        for obj in (cb, tx1, tx2):
            await g1.send({'type': 'object', 'object': obj})
            self.assertEqual((await g2.read_type('ihaveobject'))['objectid'], object_id(obj))
        self.assertTrue(await g1.is_alive())

    async def test_valid_block_with_known_tx_accepted_and_gossiped(self):
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_CB_H1})
        self.assertEqual((await g2.read_type('ihaveobject'))['objectid'], EXAMPLE_CB_H1_ID)
        await g1.send({'type': 'object', 'object': EXAMPLE_BLOCK})
        self.assertEqual((await g2.read_type('ihaveobject'))['objectid'], EXAMPLE_BLOCK_ID)
        self.assertEqual(
            self.node.object_db.get_block_state(EXAMPLE_BLOCK_ID),
            (1, {(EXAMPLE_CB_H1_ID, 0)}),
        )

    async def test_block_fetches_missing_transaction_and_validates(self):
        g1, g2 = await self.grader(), await self.grader()
        # Send block BEFORE its transaction; node must request the tx with getobject.
        await g1.send({'type': 'object', 'object': EXAMPLE_BLOCK})
        req = await g1.read_type('getobject')
        self.assertEqual(req, {'type': 'getobject', 'objectid': EXAMPLE_CB_H1_ID})
        await g1.send({'type': 'object', 'object': EXAMPLE_CB_H1})
        # Both the tx and the block must be gossiped to g2.
        ihave1 = (await g2.read_type('ihaveobject'))['objectid']
        ihave2 = (await g2.read_type('ihaveobject'))['objectid']
        self.assertEqual({ihave1, ihave2}, {EXAMPLE_CB_H1_ID, EXAMPLE_BLOCK_ID})
        self.assertTrue(self.node.object_db.has(EXAMPLE_BLOCK_ID))

    async def test_block_missing_tx_timeout_gives_unfindable_object(self):
        import connection
        old_timeout = connection.FETCH_TIMEOUT
        connection.FETCH_TIMEOUT = 0.3
        try:
            g1, g2 = await self.grader(), await self.grader()
            await g1.send({'type': 'object', 'object': EXAMPLE_BLOCK})
            req = await g1.read_type('getobject')
            self.assertEqual(req['objectid'], EXAMPLE_CB_H1_ID)
            # Node also requested the missing tx from g2 (all connected peers).
            req2 = await g2.read_type('getobject')
            self.assertEqual(req2['objectid'], EXAMPLE_CB_H1_ID)
            err = await g1.read_type('error')
            self.assertEqual(err['name'], 'UNFINDABLE_OBJECT')
            # UNFINDABLE_OBJECT is non-fatal: connection stays alive, block not stored/gossiped.
            self.assertTrue(await g1.is_alive())
            await g2.expect_silence(0.2)
            self.assertFalse(self.node.object_db.has(EXAMPLE_BLOCK_ID))
        finally:
            connection.FETCH_TIMEOUT = old_timeout

    async def test_block_with_invalid_fetched_tx_gives_invalid_ancestry(self):
        g1, g2 = await self.grader(), await self.grader()
        alice, bob = Wallet(), Wallet()
        cb = coinbase(alice.pubkey, 100, height=1)
        b1 = make_block([object_id(cb)])
        await self._store(cb)
        self.node.object_db.put_block(b1, 1, {(object_id(cb), 0)})

        # Create an invalid transaction (wrong signature) and a valid-PoW block referencing it.
        bad_tx = spend([(object_id(cb), 0, bob)], [(bob.pubkey, 50)])
        b2 = make_block([object_id(bad_tx)], previd=object_id(b1), created=b1['created'] + 1)

        await g1.send({'type': 'object', 'object': b2})
        req = await g1.read_type('getobject')
        self.assertEqual(req['objectid'], object_id(bad_tx))
        req2 = await g2.read_type('getobject')
        self.assertEqual(req2['objectid'], object_id(bad_tx))
        await g1.send({'type': 'object', 'object': bad_tx})

        err1 = await g1.read_type('error')
        err2 = await g1.read_type('error')
        self.assertEqual({err1['name'], err2['name']}, {'INVALID_TX_SIGNATURE', 'INVALID_ANCESTRY'})
        await g1.expect_closed()
        await g2.expect_silence(0.2)
        self.assertFalse(self.node.object_db.has(object_id(b2)))

    async def test_block_unavailable_parent_gives_unfindable_object(self):
        import connection
        old_timeout = connection.FETCH_TIMEOUT
        connection.FETCH_TIMEOUT = 0.3
        try:
            g1, g2 = await self.grader(), await self.grader()
            block = make_block([], previd='ee' * 32)
            await g1.send({'type': 'object', 'object': block})
            self.assertEqual((await g1.read_type('getobject'))['objectid'], 'ee' * 32)
            self.assertEqual((await g2.read_type('getobject'))['objectid'], 'ee' * 32)
            err = await g1.read_type('error')
            self.assertEqual(err['name'], 'UNFINDABLE_OBJECT')
            self.assertTrue(await g1.is_alive())
            await g2.expect_silence(0.2)
            self.assertFalse(self.node.object_db.has(object_id(block)))
            await g2.send({'type': 'getobject', 'objectid': object_id(block)})
            self.assertEqual((await g2.read_type('error'))['name'], 'UNKNOWN_OBJECT')
        finally:
            connection.FETCH_TIMEOUT = old_timeout

    async def test_invalid_blocks_rejected_and_not_gossiped(self):
        alice, bob = Wallet(), Wallet()
        cb1 = coinbase(alice.pubkey, 100, height=1)
        cb1_id = object_id(cb1)
        b1 = make_block([cb1_id], previd=GENESIS_ID, created=GENESIS_CREATED + 1)
        b1_id = object_id(b1)
        await self._store(cb1)
        self.node.object_db.put_block(b1, 1, {(cb1_id, 0)})

        # Unconfirmed coinbase for testing outpoint-not-in-utxo
        unconfirmed_cb = coinbase(alice.pubkey, 100, height=99)
        await self._store(unconfirmed_cb)
        spend_unconfirmed = spend([(object_id(unconfirmed_cb), 0, alice)], [(bob.pubkey, 50)])
        await self._store(spend_unconfirmed)

        # Double spend transactions in same block
        ds1 = spend([(cb1_id, 0, alice)], [(bob.pubkey, 40)])
        ds2 = spend([(cb1_id, 0, alice)], [(alice.pubkey, 40)])
        await self._store(ds1, ds2)

        # Spend coinbase of same block
        cb2 = coinbase(alice.pubkey, BLOCK_REWARD, height=2)
        spend_same_cb = spend([(object_id(cb2), 0, alice)], [(bob.pubkey, 10)])
        await self._store(cb2, spend_same_cb)

        # Coinbase exceeds reward + fee
        cb_greedy = coinbase(bob.pubkey, BLOCK_REWARD + 1, height=2)
        await self._store(cb_greedy)

        # Coinbase wrong height
        cb_bad_height = coinbase(bob.pubkey, BLOCK_REWARD, height=5)
        await self._store(cb_bad_height)

        cases = [
            ('wrong target', mine(dict(EXAMPLE_BLOCK, T='0000abd' + '0' * 57)), 'INVALID_FORMAT'),
            ('invalid pow', unmine(EXAMPLE_BLOCK), 'INVALID_BLOCK_POW'),
            ('fake genesis', make_block([], previd=None), 'INVALID_GENESIS'),
            ('timestamp <= parent', make_block([], previd=b1_id, created=b1['created']),
             'INVALID_BLOCK_TIMESTAMP'),
            ('timestamp in future', make_block([], previd=b1_id, created=10 ** 12),
             'INVALID_BLOCK_TIMESTAMP'),
            ('double spend in block',
             make_block([object_id(ds1), object_id(ds2)], previd=b1_id, created=b1['created'] + 1),
             'INVALID_TX_OUTPOINT'),
            ('spend not in utxo',
             make_block([object_id(spend_unconfirmed)], previd=b1_id, created=b1['created'] + 1),
             'INVALID_TX_OUTPOINT'),
            ('spend same-block coinbase',
             make_block([object_id(cb2), object_id(spend_same_cb)], previd=b1_id, created=b1['created'] + 1),
             'INVALID_TX_OUTPOINT'),
            ('coinbase exceeds reward',
             make_block([object_id(cb_greedy)], previd=b1_id, created=b1['created'] + 1),
             'INVALID_BLOCK_COINBASE'),
            ('coinbase wrong height',
             make_block([object_id(cb_bad_height)], previd=b1_id, created=b1['created'] + 1),
             'INVALID_BLOCK_COINBASE'),
        ]
        for desc, bad_block, err_name in cases:
            with self.subTest(desc=desc):
                await self._expect_rejected(bad_block, err_name)

    async def test_multi_block_chain_utxo_execution(self):
        g1, g2 = await self.grader(), await self.grader()
        alice, bob = Wallet(), Wallet()
        cb1 = coinbase(alice.pubkey, BLOCK_REWARD, height=1)
        b1 = make_block([object_id(cb1)], previd=GENESIS_ID, created=GENESIS_CREATED + 1)

        tx1 = spend([(object_id(cb1), 0, alice)], [(bob.pubkey, 1000), (alice.pubkey, BLOCK_REWARD - 1500)])
        cb2 = coinbase(bob.pubkey, BLOCK_REWARD + 500, height=2)
        b2 = make_block([object_id(cb2), object_id(tx1)], previd=object_id(b1), created=b1['created'] + 1)

        for obj in (cb1, b1, tx1, cb2, b2):
            await g1.send({'type': 'object', 'object': obj})
            self.assertEqual((await g2.read_type('ihaveobject'))['objectid'], object_id(obj))

        height, utxo = self.node.object_db.get_block_state(object_id(b2))
        self.assertEqual(height, 2)
        self.assertEqual(utxo, {(object_id(cb2), 0), (object_id(tx1), 0), (object_id(tx1), 1)})

    async def test_mempool_messages_still_ignored(self):
        g1 = await self.grader()
        for msg in ({'type': 'getmempool'}, {'type': 'mempool', 'txids': []}):
            await g1.send(msg)
        self.assertTrue(await g1.is_alive())

    # ---------- Task 4: recursive fetching and longest chain ----------

    def _chain(self, length, start=None, owner=None, first_height=1):
        """Build a valid chain of blocks with one coinbase each: [(cb, block), ...]."""
        owner = owner or Wallet()
        prev_id, created = GENESIS_ID, GENESIS_CREATED
        if start is not None:
            prev_id, created = object_id(start), start['created']
        chain = []
        for i in range(length):
            cb = coinbase(owner.pubkey, BLOCK_REWARD, height=first_height + i)
            created += 10
            b = make_block([object_id(cb)], previd=prev_id, created=created)
            chain.append((cb, b))
            prev_id = object_id(b)
        return chain

    async def _serve(self, g, objects, count=None):
        """Answer getobject requests of the node on g with objects (dict oid -> obj)."""
        served = 0
        while count is None or served < count:
            req = await g.read_type('getobject', timeout=3.0)
            obj = objects.get(req['objectid'])
            if obj is not None:
                await g.send({'type': 'object', 'object': obj})
                served += 1

    async def test_getchaintip_returns_genesis_on_fresh_node(self):
        g1 = await self.grader()
        await g1.send({'type': 'getchaintip'})
        self.assertEqual(await g1.read_type('chaintip'), {'type': 'chaintip', 'blockid': GENESIS_ID})

    async def test_chain_sent_tip_first_is_fetched_recursively(self):
        g1, g2 = await self.grader(), await self.grader()
        chain = self._chain(6)
        objects = {object_id(o): o for pair in chain for o in pair}
        tip = chain[-1][1]
        server = asyncio.ensure_future(self._serve(g1, objects))
        try:
            await g1.send({'type': 'object', 'object': tip})
            for _ in range(60):
                if self.node.object_db.has(object_id(tip)):
                    break
                await asyncio.sleep(0.1)
        finally:
            server.cancel()
        self.assertTrue(self.node.object_db.has(object_id(tip)))
        self.assertEqual(self.node.object_db.get_block_state(object_id(tip))[0], 6)
        await g2.send({'type': 'getchaintip'})
        self.assertEqual((await g2.read_type('chaintip'))['blockid'], object_id(tip))

    async def test_invalid_ancestor_gives_invalid_ancestry(self):
        g1, g2 = await self.grader(), await self.grader()
        chain = self._chain(3)
        # Middle block: coinbase with wrong height -> invalid; its child depends on it.
        bad_cb = coinbase(Wallet().pubkey, BLOCK_REWARD, height=7)
        b1 = chain[0][1]
        bad_b2 = make_block([object_id(bad_cb)], previd=object_id(b1), created=b1['created'] + 10)
        cb3 = coinbase(Wallet().pubkey, BLOCK_REWARD, height=3)
        b3 = make_block([object_id(cb3)], previd=object_id(bad_b2), created=bad_b2['created'] + 10)
        objects = {object_id(o): o for o in (chain[0][0], b1, bad_cb, bad_b2, cb3)}
        server = asyncio.ensure_future(self._serve(g2, objects))
        try:
            await g1.send({'type': 'object', 'object': b3})
            err = await g1.read_type('error', timeout=5.0)
            self.assertEqual(err['name'], 'INVALID_ANCESTRY')
        finally:
            server.cancel()
        self.assertTrue(self.node.object_db.has(object_id(b1)))
        self.assertFalse(self.node.object_db.has(object_id(bad_b2)))
        self.assertFalse(self.node.object_db.has(object_id(b3)))
        await g1.expect_closed()  # INVALID_ANCESTRY is fatal
        g3 = await self.grader()
        await g3.send({'type': 'getchaintip'})
        self.assertEqual((await g3.read_type('chaintip'))['blockid'], object_id(b1))
        await g3.send({'type': 'getobject', 'objectid': object_id(b3)})
        self.assertEqual((await g3.read_type('error'))['name'], 'UNKNOWN_OBJECT')

    async def test_longest_chain_rule(self):
        g1 = await self.grader()
        short = self._chain(2)
        long = self._chain(4)
        for chain in (long, short):
            for cb, b in chain:
                await g1.send({'type': 'object', 'object': cb})
                await g1.send({'type': 'object', 'object': b})
        for _ in range(30):
            if self.node.object_db.has(object_id(short[-1][1])):
                break
            await asyncio.sleep(0.05)
        await g1.send({'type': 'getchaintip'})
        self.assertEqual((await g1.read_type('chaintip'))['blockid'], object_id(long[-1][1]))
        # A fork that becomes longer takes over, old blocks stay stored.
        ext = self._chain(3, start=short[-1][1], first_height=3)
        for cb, b in ext:
            await g1.send({'type': 'object', 'object': cb})
            await g1.send({'type': 'object', 'object': b})
        for _ in range(30):
            if self.node.object_db.has(object_id(ext[-1][1])):
                break
            await asyncio.sleep(0.05)
        await g1.send({'type': 'getchaintip'})
        self.assertEqual((await g1.read_type('chaintip'))['blockid'], object_id(ext[-1][1]))
        self.assertTrue(self.node.object_db.has(object_id(long[-1][1])))

    async def test_chaintip_unknown_block_is_requested(self):
        g1, g2 = await self.grader(), await self.grader()
        chain = self._chain(2)
        tip_id = object_id(chain[-1][1])
        await g1.send({'type': 'chaintip', 'blockid': tip_id})
        self.assertEqual((await g2.read_type('getobject'))['objectid'], tip_id)

    async def test_chaintip_known_non_block_is_invalid_format(self):
        g1 = await self.grader()
        await self._store(EXAMPLE_COINBASE)
        await g1.send({'type': 'chaintip', 'blockid': EXAMPLE_COINBASE_ID})
        self.assertEqual((await g1.read_type('error'))['name'], 'INVALID_FORMAT')
        await g1.expect_closed()

    async def test_chaintip_bad_pow_is_invalid_block_pow(self):
        g1 = await self.grader()
        await g1.send({'type': 'chaintip', 'blockid': 'ff' * 32})
        self.assertEqual((await g1.read_type('error'))['name'], 'INVALID_BLOCK_POW')
        await g1.expect_closed()

    async def test_chaintip_survives_restart(self):
        g1 = await self.grader()
        for cb, b in self._chain(2):
            await g1.send({'type': 'object', 'object': cb})
            await g1.send({'type': 'object', 'object': b})
        await g1.send({'type': 'getchaintip'})
        tip = (await g1.read_type('chaintip'))['blockid']
        await self.stop_node()
        await self.start_node()
        g2 = await self.grader()
        await g2.send({'type': 'getchaintip'})
        self.assertEqual((await g2.read_type('chaintip'))['blockid'], tip)

    async def test_recursive_transaction_chain_fetched(self):
        g1, g2 = await self.grader(), await self.grader()
        alice, bob, carol = Wallet(), Wallet(), Wallet()
        cb = coinbase(alice.pubkey, 100, height=1)
        tx1 = spend([(object_id(cb), 0, alice)], [(bob.pubkey, 90)])
        tx2 = spend([(object_id(tx1), 0, bob)], [(carol.pubkey, 80)])
        tx3 = spend([(object_id(tx2), 0, carol)], [(alice.pubkey, 70)])
        objects = {object_id(o): o for o in (cb, tx1, tx2)}

        server = asyncio.ensure_future(self._serve(g1, objects))
        try:
            await g1.send({'type': 'object', 'object': tx3})
            for _ in range(50):
                if self.node.object_db.has(object_id(tx3)):
                    break
                await asyncio.sleep(0.05)
        finally:
            server.cancel()
        for o in (cb, tx1, tx2, tx3):
            self.assertTrue(self.node.object_db.has(object_id(o)))
        gossiped = {(await g2.read_type('ihaveobject'))['objectid'] for _ in range(4)}
        self.assertEqual(gossiped, {object_id(o) for o in (cb, tx1, tx2, tx3)})

    async def test_chaintip_triggers_full_chain_sync(self):
        g1, g2 = await self.grader(), await self.grader()
        chain = self._chain(3)
        objects = {object_id(o): o for pair in chain for o in pair}
        tip_id = object_id(chain[-1][1])
        server = asyncio.ensure_future(self._serve(g1, objects))
        try:
            await g1.send({'type': 'chaintip', 'blockid': tip_id})
            for _ in range(60):
                if self.node.object_db.has(tip_id):
                    break
                await asyncio.sleep(0.05)
        finally:
            server.cancel()
        self.assertTrue(self.node.object_db.has(tip_id))
        await g2.send({'type': 'getchaintip'})
        self.assertEqual((await g2.read_type('chaintip'))['blockid'], tip_id)

    async def test_transitive_unfindable_object(self):
        import connection
        old_timeout = connection.FETCH_TIMEOUT
        connection.FETCH_TIMEOUT = 0.3
        try:
            g1, g2 = await self.grader(), await self.grader()
            missing_b1_id = 'ee' * 32
            b2 = make_block([], previd=missing_b1_id, created=GENESIS_CREATED + 10)
            b3 = make_block([], previd=object_id(b2), created=b2['created'] + 10)
            server = asyncio.ensure_future(self._serve(g1, {object_id(b2): b2}))
            try:
                await g1.send({'type': 'object', 'object': b3})
                # Wait until b2 has been requested and served so b3 moves to validation phase.
                for _ in range(30):
                    if self.node.pending.in_progress(object_id(b2)):
                        break
                    await asyncio.sleep(0.02)
            finally:
                server.cancel()
                try:
                    await server
                except asyncio.CancelledError:
                    pass
            err1 = await g1.read_type('error', timeout=3.0)
            err2 = await g1.read_type('error', timeout=3.0)
            self.assertEqual(err1['name'], 'UNFINDABLE_OBJECT')
            self.assertEqual(err2['name'], 'UNFINDABLE_OBJECT')
            self.assertTrue(await g1.is_alive())
            self.assertFalse(self.node.object_db.has(object_id(b2)))
            self.assertFalse(self.node.object_db.has(object_id(b3)))
            await g2.read_type('getobject')  # getobject(b3's missing b2)
            await g2.read_type('getobject')  # getobject(b2's missing b1)
            await g2.expect_silence(0.2)
        finally:
            connection.FETCH_TIMEOUT = old_timeout

    async def test_early_block_rejection_with_missing_parent(self):
        alice, bob = Wallet(), Wallet()
        cb1 = coinbase(alice.pubkey, 100, height=1)
        tx = spend([(object_id(cb1), 0, alice)], [(bob.pubkey, 60)])  # fee 40
        cb_greedy = coinbase(bob.pubkey, BLOCK_REWARD + 41, height=2)
        await self._store(cb1, tx, cb_greedy)
        b2 = make_block([object_id(cb_greedy), object_id(tx)], previd='ee' * 32)
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': b2})
        err = await g1.read_type('error', timeout=1.0)
        self.assertEqual(err['name'], 'INVALID_BLOCK_COINBASE')
        await g1.expect_closed()
        await g2.expect_silence(0.2)
        self.assertFalse(self.node.object_db.has(object_id(b2)))

    async def test_early_block_rejection_wrong_coinbase_height_with_missing_tx(self):
        alice = Wallet()
        b1 = make_block([], previd=GENESIS_ID, created=GENESIS_CREATED + 10)
        self.node.object_db.put_block(b1, 1, set())
        cb_bad = coinbase(alice.pubkey, BLOCK_REWARD, height=9)
        await self._store(cb_bad)
        b2 = make_block(
            [object_id(cb_bad), 'dd' * 32], previd=object_id(b1), created=b1['created'] + 10
        )
        g1, g2 = await self.grader(), await self.grader()
        await g1.send({'type': 'object', 'object': b2})
        err = await g1.read_type('error', timeout=1.0)
        self.assertEqual(err['name'], 'INVALID_BLOCK_COINBASE')
        await g1.expect_closed()
        await g2.expect_silence(0.2)
        self.assertFalse(self.node.object_db.has(object_id(b2)))

    async def test_object_before_hello_is_invalid_handshake(self):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        g = Grader(reader, writer)
        self.graders.append(g)
        await g.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        msg = await g.read_type('error')
        self.assertEqual(msg['name'], 'INVALID_HANDSHAKE')
        self.assertFalse(self.node.object_db.has(EXAMPLE_COINBASE_ID))

    # ---------- Persistence ----------

    async def test_objects_survive_node_restart(self):
        g1 = await self.grader()
        await g1.send({'type': 'object', 'object': EXAMPLE_COINBASE})
        await g1.send({'type': 'getobject', 'objectid': EXAMPLE_COINBASE_ID})
        await g1.read_type('object')
        await self.stop_node()
        await self.start_node()
        g2 = await self.grader()
        await g2.send({'type': 'getobject', 'objectid': EXAMPLE_COINBASE_ID})
        self.assertEqual((await g2.read_type('object'))['object'], EXAMPLE_COINBASE)


if __name__ == '__main__':
    unittest.main()
