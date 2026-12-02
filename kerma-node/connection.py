"""Handling of a single peer connection: handshake, parsing and message dispatch."""

import asyncio
import json
import logging
import time
from typing import Any, Optional, Tuple

from blocks import execute_block, has_valid_pow, validate_block_header
from objects import KermaError, object_id, validate_transaction
from pending import INVALID, UNFINDABLE, VALID, PendingObjects
from protocol import serialize_canonical_json, validate_message

logger = logging.getLogger('Connection')

# Seconds to wait for the remote hello message.
HANDSHAKE_TIMEOUT = 20.0
# Maximum length of a single message line in bytes.
STREAM_LIMIT = 1024 * 1024
# Seconds to wait for missing objects (parent blocks, transactions) to arrive.
FETCH_TIMEOUT = 5.0


def _reject_constant(name: str):
    """json.loads hook: NaN and Infinity are not valid JSON."""
    raise ValueError(f'Invalid JSON constant {name}')


class ConnectionHandler:
    """Runs the protocol for one TCP connection (inbound or outbound)."""

    def __init__(
            self,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
            peer_manager,
            is_outbound: bool = False,
            remote_peer_str: Optional[str] = None,
            object_db=None,
            network=None,
    ):
        """Store the stream objects and connection metadata.

        remote_peer_str is the 'host:port' we connected to (outbound only).
        object_db is the ObjectDB used for object exchange.
        network provides register(handler), unregister(handler) and
        broadcast(msg, exclude) for gossiping (usually the KermaNode).
        """
        self.reader = reader
        self.writer = writer
        self.peer_manager = peer_manager
        self.is_outbound = is_outbound
        self.remote_peer_str = remote_peer_str
        self.object_db = object_db
        self.network = network
        # Shared bookkeeping of validations that wait for other objects.
        self.pending = getattr(network, 'pending', None) or PendingObjects()
        self.handshake_done = False
        self.is_closed = False
        self.label = remote_peer_str or str(writer.get_extra_info('peername'))

    # ---------- Sending ----------

    async def send_msg(self, msg: dict) -> None:
        """Send a message as canonical JSON; close the connection if sending fails."""
        if self.is_closed:
            return
        try:
            self.writer.write(serialize_canonical_json(msg))
            await self.writer.drain()
        except Exception as e:
            logger.warning(f'[{self.label}] Error sending message: {e}')
            self.close()

    async def send_error_and_close(self, error_name: str, msg: str = '') -> None:
        """Send an error message and close the connection.

        For outbound connections the peer is also removed from the known peers.
        """
        logger.warning(f'[{self.label}] Sending {error_name} ({msg}) and closing.')
        await self.send_msg(
            {'type': 'error', 'name': error_name, 'msg': msg or error_name}
        )
        if self.is_outbound and self.remote_peer_str:
            self.peer_manager.remove_peer(self.remote_peer_str)
        self.close()

    def close(self) -> None:
        """Close the underlying stream (safe to call multiple times)."""
        if not self.is_closed:
            self.is_closed = True
            if self.network is not None:
                self.network.unregister(self)
            try:
                self.writer.close()
            except Exception:
                pass

    # ---------- Receiving ----------

    @staticmethod
    def _parse_line(line: bytes) -> Tuple[Any, Optional[str]]:
        """Decode and parse one line as JSON.

        Returns (message, None) on success or (None, error_text) on failure.
        """
        try:
            return json.loads(line.decode('utf-8'), parse_constant=_reject_constant), None
        except Exception as e:
            return None, f'Invalid JSON: {e}'

    async def _read_first_line(self) -> Optional[bytes]:
        """Read the next non-empty line; return None if the connection was closed."""
        while True:
            line = await self.reader.readline()
            if not line:
                return None
            if line.strip():
                return line

    # ---------- Main flow ----------

    async def handle(self) -> None:
        """Run the connection until it ends and always close it afterwards."""
        try:
            await self._run()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f'[{self.label}] Unexpected error in connection')
        finally:
            self.close()

    async def _run(self) -> None:
        """Perform the handshake and process incoming messages."""
        # Send hello followed by getpeers right away.
        await self.send_msg(
            {'type': 'hello', 'version': '0.10.0', 'agent': 'KermaNode-Python'}
        )
        await self.send_msg({'type': 'getpeers'})
        await self.send_msg({'type': 'getchaintip'})

        # Wait for the remote hello (at most HANDSHAKE_TIMEOUT seconds).
        try:
            line = await asyncio.wait_for(
                self._read_first_line(), timeout=HANDSHAKE_TIMEOUT
            )
        except asyncio.TimeoutError:
            await self.send_error_and_close(
                'INVALID_HANDSHAKE', 'No hello received within 20 seconds'
            )
            return
        except ValueError:
            await self.send_error_and_close('INVALID_FORMAT', 'Message too long')
            return
        except OSError:
            return

        if line is None:
            return

        msg, parse_err = self._parse_line(line)
        if parse_err:
            await self.send_error_and_close('INVALID_FORMAT', parse_err)
            return

        ok, err_name, detail = validate_message(msg)
        if not ok:
            await self.send_error_and_close(err_name, detail)
            return

        if msg['type'] != 'hello':
            await self.send_error_and_close(
                'INVALID_HANDSHAKE', 'First message must be hello'
            )
            return

        self.handshake_done = True
        if self.is_outbound and self.remote_peer_str:
            self.peer_manager.record_success(self.remote_peer_str)
        if self.network is not None:
            self.network.register(self)

        # Process all further messages.
        while not self.is_closed:
            try:
                line = await self.reader.readline()
            except ValueError:
                await self.send_error_and_close('INVALID_FORMAT', 'Message too long')
                return
            except OSError:
                return

            if not line:
                return  # connection closed by the remote peer
            if not line.strip():
                continue

            msg, parse_err = self._parse_line(line)
            if parse_err:
                await self.send_error_and_close('INVALID_FORMAT', parse_err)
                return

            ok, err_name, detail = validate_message(msg)
            if not ok:
                await self.send_error_and_close(err_name, detail)
                return

            msg_type = msg['type']

            if msg_type == 'hello':
                await self.send_error_and_close(
                    'INVALID_HANDSHAKE', 'Handshake already completed'
                )
                return

            elif msg_type == 'getpeers':
                await self.send_msg(
                    {'type': 'peers', 'peers': self.peer_manager.get_peers_for_msg()}
                )

            elif msg_type == 'peers':
                self.peer_manager.add_peers(msg['peers'])

            elif msg_type == 'error':
                logger.warning(
                    f'[{self.label}] Received error: {msg.get("name")} - {msg.get("msg")}'
                )

            elif msg_type in ('getobject', 'ihaveobject', 'object'):
                oid = object_id(msg['object']) if msg_type == 'object' else None
                try:
                    await self._handle_object_message(msg)
                except KermaError as e:
                    await self._report_error(e, oid)
                    if e.fatal:
                        return

            elif msg_type == 'getchaintip':
                if self.object_db is not None:
                    tip_id, _ = self.object_db.get_chaintip()
                    await self.send_msg({'type': 'chaintip', 'blockid': tip_id})

            elif msg_type == 'chaintip':
                try:
                    await self._handle_chaintip(msg['blockid'])
                except KermaError as e:
                    await self._report_error(e)
                    if e.fatal:
                        return

            else:
                # Valid message types without handling are ignored (mempool).
                logger.debug(f'[{self.label}] Ignoring message type: {msg_type}')

    async def _report_error(self, e: KermaError, oid: Optional[str] = None) -> None:
        """Send an error for an object (oid) to the peer.

        Validations waiting for oid are notified first, so that their errors
        (INVALID_ANCESTRY / UNFINDABLE_OBJECT) are still sent. For fatal errors
        the connection is closed afterwards (and an outbound peer is forgotten).
        """
        logger.warning(f'[{self.label}] Sending {e.name} ({e.msg})')
        await self.send_msg({'type': 'error', 'name': e.name, 'msg': e.msg})
        if oid is not None:
            await self.pending.fail(oid, INVALID if e.fatal else UNFINDABLE)
        if e.fatal:
            if self.is_outbound and self.remote_peer_str:
                self.peer_manager.remove_peer(self.remote_peer_str)
            self.close()

    # ---------- Object exchange ----------

    async def _handle_object_message(self, msg: dict) -> None:
        """Handle getobject, ihaveobject and object messages.

        Raises KermaError if an error has to be reported to the peer.
        """
        if self.object_db is None:
            return
        msg_type = msg['type']

        if msg_type == 'getobject':
            obj = self.object_db.get(msg['objectid'])
            if obj is None:
                raise KermaError(
                    'UNKNOWN_OBJECT', f'Object {msg["objectid"]} is not known'
                )
            await self.send_msg({'type': 'object', 'object': obj})

        elif msg_type == 'ihaveobject':
            if not self.object_db.has(msg['objectid']):
                await self.send_msg({'type': 'getobject', 'objectid': msg['objectid']})

        elif msg_type == 'object':
            await self._receive_object(msg['object'])

    async def _handle_chaintip(self, blockid: str) -> None:
        """Fetch an unknown chain tip (which triggers validation of the whole chain)."""
        if self.object_db is None:
            return
        obj = self.object_db.get(blockid)
        if obj is not None:
            if obj.get('type') != 'block':
                raise KermaError('INVALID_FORMAT', f'Chain tip {blockid} is not a block')
            return
        if not has_valid_pow(blockid):
            raise KermaError('INVALID_BLOCK_POW', f'Chain tip {blockid} does not meet the mining target')
        if not self.pending.in_progress(blockid):
            await self._broadcast({'type': 'getobject', 'objectid': blockid})

    async def _receive_object(self, obj: dict) -> None:
        """Validate, store and gossip a received object; known objects are ignored.

        Objects that reference unknown objects are put on hold: the unknown
        objects are requested from all peers and validation continues in the
        background once they have been received and validated (recursively).
        """
        oid = object_id(obj)
        if self.object_db.has(oid) or self.pending.in_progress(oid):
            logger.debug(f'[{self.label}] Ignoring known object {oid}')
            return

        obj_type = obj.get('type')
        if obj_type == 'transaction':
            missing = validate_transaction(obj, self.object_db, missing_ok=True)
            if not missing:
                self.object_db.put(obj)
                await self._object_stored(oid, obj_type)
                return
            self.pending.start(oid)
            self._spawn(self._validate_later(oid, missing, lambda: self._finish_transaction(obj, oid)))
        elif obj_type == 'block':
            await self._receive_block(obj, oid)
        else:
            raise KermaError('INVALID_FORMAT', f'Unknown object type {obj_type!r}')

    async def _finish_transaction(self, tx: dict, oid: str) -> None:
        """Validate a transaction whose inputs are all known; store and gossip it."""
        validate_transaction(tx, self.object_db)
        self.object_db.put(tx)
        await self._object_stored(oid, 'transaction')

    async def _object_stored(self, oid: str, obj_type: str) -> None:
        """Notify waiting validations about a new valid object and gossip it."""
        logger.info(f'[{self.label}] Stored new valid {obj_type} {oid}')
        self.pending.resolve(oid, VALID)
        await self._broadcast({'type': 'ihaveobject', 'objectid': oid})

    async def _broadcast(self, msg: dict) -> None:
        """Send msg to all connected peers (or only this peer without a network)."""
        if self.network is not None:
            await self.network.broadcast(msg)
        else:
            await self.send_msg(msg)

    async def _validate_later(self, oid: str, missing: list, finish) -> None:
        """Fetch the missing objects, wait for their validation, then finish oid.

        Errors are reported to this peer; waiting objects are notified so that
        they fail with INVALID_ANCESTRY / UNFINDABLE_OBJECT.
        """
        try:
            await self._fetch_and_wait(missing)
            await finish()
        except KermaError as e:
            await self._report_error(e, oid)
        except asyncio.CancelledError:
            self.pending.resolve(oid, UNFINDABLE)
            raise
        except Exception:
            logger.exception(f'[{self.label}] Unexpected error validating {oid}')
            self.pending.resolve(oid, UNFINDABLE)

    async def _fetch_and_wait(self, oids: list) -> None:
        """Request all unknown oids from all peers at once and wait for their validation.

        Raises UNFINDABLE_OBJECT if an object is not received within FETCH_TIMEOUT
        seconds and INVALID_ANCESTRY if one of them is invalid.
        """
        missing = [o for o in dict.fromkeys(oids) if not self.object_db.has(o)]
        if not missing:
            return
        to_request = [o for o in missing if not self.pending.in_progress(o)]

        async def request_missing():
            for o in to_request:
                await self._broadcast({'type': 'getobject', 'objectid': o})

        await self.pending.wait_all(missing, FETCH_TIMEOUT, request_missing)

    # ---------- Blocks ----------

    async def _receive_block(self, block: dict, oid: str) -> None:
        """Validate a new block; fetch an unknown parent and missing transactions.

        If the parent and all transactions are known, the block is validated
        right away. Otherwise validation continues in the background and the
        result (stored + gossiped, or an error) is reported later.
        """
        validate_block_header(block, oid, time.time())

        previd = block['previd']
        parent = self.object_db.get(previd)
        if parent is not None:
            # Checks that are already possible with the known parent.
            if parent.get('type') != 'block':
                raise KermaError('INVALID_FORMAT', f'previd {previd} does not refer to a block')
            if block['created'] <= parent['created']:
                raise KermaError(
                    'INVALID_BLOCK_TIMESTAMP',
                    f'created {block["created"]} is not later than the parent ({parent["created"]})',
                )

        missing = [] if parent is not None else [previd]
        missing += [t for t in dict.fromkeys(block['txids'])
                    if t != previd and not self.object_db.has(t)]
        if not missing:
            await self._finish_block(block, oid)
            return

        self.pending.start(oid)
        self._spawn(self._validate_later(oid, missing, lambda: self._finish_block(block, oid)))

    async def _finish_block(self, block: dict, oid: str) -> None:
        """Execute the block on its parent's UTXO set; store and gossip it if valid.

        The chain tip is updated by the database if the block extends the longest chain.
        """
        previd = block['previd']
        parent = self.object_db.get(previd)
        state = self.object_db.get_block_state(previd)
        if parent is None or parent.get('type') != 'block' or state is None:
            raise KermaError('INVALID_FORMAT', f'previd {previd} does not refer to a block')
        parent_height, parent_utxo = state

        txs = [self.object_db.get(txid) for txid in block['txids']]
        height, utxo = execute_block(
            block, parent, parent_height, parent_utxo, txs,
            self.object_db.get, time.time(),
        )
        self.object_db.put_block(block, height, utxo)
        await self._object_stored(oid, f'block (height {height})')

    def _spawn(self, coro) -> None:
        """Run a background task (tracked by the node if available)."""
        if self.network is not None and hasattr(self.network, '_spawn'):
            self.network._spawn(coro)
        else:
            asyncio.ensure_future(coro)