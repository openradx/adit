import asyncio
import inspect
import json
import logging
import struct
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from os import PathLike
from pathlib import Path
from typing import Any, BinaryIO

from aiofiles import os

BUFFER_SIZE = 64 * 1024  # 64kb

# A new subscriber gets two confirmations: the ack line once the server registered it, before
# any frame, and later a `synced` control frame with the replay token, behind the files the
# server still held for its topic (if any). The client's own sync tokens must differ from it.
SUBSCRIBED_ACK = b"subscribed\n"
REPLAY_SYNC_TOKEN = "replay"

SubscribeHandler = Callable[["FileTransmitSession"], None | Awaitable[None]]
UnsubscribeHandler = Callable[[str], None | Awaitable[None]]
FileSentHandler = Callable[[], None]
SubscribedHandler = Callable[[], None]
SyncedHandler = Callable[[str], None]
SyncRequestHandler = Callable[["FileTransmitSession", str], Awaitable[None]]
Metadata = dict[str, str]
FileReceivedHandler = Callable[[str, Metadata], Awaitable[bool | None] | bool | None]

logger = logging.getLogger(__name__)


# Called once a session is done with a file, with whether the session sent it completely
Release = Callable[[bool], None]

# Header bytes, the file to send after them (None for a control frame) and the release of the file
Frame = tuple[bytes, PathLike | str | None, Release | None]


def file_frame_header(file_size: int, metadata: Metadata | None) -> bytes:
    """The header of a frame that sends a file of that size with the metadata."""
    return struct.pack("!I", file_size) + (json.dumps(metadata or {}) + "\n").encode()


class FileTransmitSession:
    """Each client connection to the server is represented by a session.

    A session has its own queue of frames and one sender task that writes them, so a client that
    reads slowly or not at all only holds up its own files. Besides files, the frames include
    control frames: frames of size 0 whose metadata has a "control" key, e.g. the answer to a
    sync request of the client. The client may name a scope within its topic: the session takes
    no file published with another scope, and the subscribe handler interprets it as well.
    """

    def __init__(
        self,
        topic: str,
        writer: asyncio.StreamWriter,
        write_timeout: float,
        scope: str | None = None,
    ):
        self.topic = topic
        self.scope = scope
        self.closed = False
        self._writer = writer
        self._write_timeout = write_timeout
        self._frames: asyncio.Queue[Frame] = asyncio.Queue()
        self._sender: asyncio.Task | None = None

    def start(self) -> None:
        self._sender = asyncio.create_task(self._send_frames())

    def queue_frame(
        self,
        header: bytes,
        file_path: PathLike | str | None = None,
        release: Release | None = None,
    ) -> bool:
        """Queue a frame, the header followed by the file if any, behind the frames before it.

        Returns False if the session is closed. Otherwise `release` is called once the session
        is done with the frame, with True if it was sent and False if it failed or the session
        closed before.
        """
        if self.closed:
            return False
        self._frames.put_nowait((header, file_path, release))
        return True

    def queue_synced(self, token: str) -> bool:
        """Queue the answer to a sync request behind the frames queued before it.

        Returns False if the session is closed.
        """
        return self.queue_frame(file_frame_header(0, {"control": "synced", "token": token}))

    async def close(self) -> None:
        self.closed = True
        if self._sender:
            self._sender.cancel()
        # The cancelled sender takes no further frame, so these are released only here
        while not self._frames.empty():
            _, _, release = self._frames.get_nowait()
            if release:
                release(False)
        if self._sender:
            await asyncio.wait([self._sender])

    async def _send_frames(self) -> None:
        while True:
            header, file_path, release = await self._frames.get()
            sent = False
            try:
                await self._write_frame(header, file_path)
                sent = True
            except Exception as err:
                # The frame is cut off, so the client can no longer read this stream. Closing
                # the connection makes the connection handler close the session, which releases
                # the frames still queued.
                if isinstance(err, ConnectionError):
                    # Also when a client is finished while frames are still on their way to it
                    logger.info("Subscriber of topic %s disconnected: %r", self.topic, err)
                else:
                    reason = (
                        f"took no data for {self._write_timeout} s"
                        if isinstance(err, TimeoutError)
                        else repr(err)
                    )
                    logger.warning(
                        "Disconnecting a subscriber of topic %s, sending failed: %s",
                        self.topic,
                        reason,
                    )
                self.closed = True
                self._writer.transport.abort()
                return
            finally:
                if release:
                    release(sent)

    async def _write_frame(self, header: bytes, file_path: PathLike | str | None) -> None:
        if file_path is None:
            self._writer.write(header)
            await self._drain()
            return

        file = await _open_to_read(file_path)
        try:
            self._writer.write(header)
            await self._drain()
            while chunk := await asyncio.to_thread(file.read, BUFFER_SIZE):
                self._writer.write(chunk)
                await self._drain()
        finally:
            file.close()

    async def _drain(self) -> None:
        # A client that takes no data for this long is regarded as hung
        await asyncio.wait_for(self._writer.drain(), self._write_timeout)


async def _open_to_read(file_path: PathLike | str) -> BinaryIO:
    """Open a file to read in a thread, and close it if the caller is cancelled meanwhile.

    The thread goes on after a cancellation (e.g. of the sender of a session that closes), so
    otherwise the file it opened would be left to the garbage collector.
    """
    opening = asyncio.ensure_future(asyncio.to_thread(open, file_path, "rb"))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        opening.add_done_callback(_close_opened_file)
        raise


def _close_opened_file(opening: asyncio.Future[Any]) -> None:
    if not opening.cancelled() and opening.exception() is None:
        opening.result().close()


class FileTransmitServer:
    """A file transmit server that can be used to send files to clients.

    Clients can subscribe to a topic and will receive all files that are published
    to this topic.
    """

    _server: asyncio.Server | None = None
    _subscribe_handler: SubscribeHandler | None = None
    _unsubscribe_handler: UnsubscribeHandler | None = None
    _sync_request_handler: SyncRequestHandler | None = None

    def __init__(self, host: str, port: int, write_timeout: float):
        self._host = host
        self._port = port
        self._write_timeout = write_timeout
        self._sessions: list[FileTransmitSession] = []

    def set_subscribe_handler(self, subscribe_handler: SubscribeHandler | None):
        """Called with the session of a client once its subscription is acknowledged.

        Frames the handler queues to the session follow the files published to it so far.
        """
        self._subscribe_handler = subscribe_handler

    def set_unsubscribe_handler(self, unsubscribe_handler: UnsubscribeHandler | None):
        """Called when a client unsubscribes from a topic."""
        self._unsubscribe_handler = unsubscribe_handler

    def set_sync_request_handler(self, handler: SyncRequestHandler | None):
        """Called with the session and the token when a client requests a sync.

        The handler answers with `session.queue_synced(token)` once everything that should
        precede the answer was queued to the session.
        """
        self._sync_request_handler = handler

    async def publish_file(
        self,
        topic: str,
        file_path: PathLike | str,
        metadata: dict[str, str] | None = None,
        release: Release | None = None,
        scope: str | None = None,
    ) -> int:
        """Queues a file to all clients that subscribed to the given topic.

        A file with a scope only goes to the clients that subscribed without one or to the same.

        Returns the number of clients that took the file. `release` is called once all of them
        are done with it (sent, failed or disconnected), right away if none took it, with
        whether any of them sent it. If the file can't be framed (e.g. it doesn't exist), the
        error propagates and nothing is queued.
        """
        header = file_frame_header(await os.path.getsize(file_path), metadata)

        remaining = 0
        delivered = False

        def release_one(sent: bool):
            nonlocal remaining, delivered
            assert remaining > 0
            remaining -= 1
            delivered = delivered or sent
            if remaining == 0 and release:
                release(delivered)

        # No await from here on: the sessions can't change meanwhile, and no session can be done
        # with the file before all of them are counted.
        taken = 0
        for session in self._sessions:
            if session.topic != topic or (scope and session.scope and session.scope != scope):
                continue
            if session.queue_frame(header, file_path, release_one):
                taken += 1
        remaining = taken
        if not taken and release:
            release(False)
        return taken

    async def start(self):
        self._server = await asyncio.start_server(self._handle_connection, self._host, self._port)
        logger.info(f"File transmit server serving on {self._host or '*'}:{self._port}")

        async with self._server:
            try:
                await self._server.serve_forever()
            except asyncio.CancelledError:
                pass
            finally:
                logger.info("File transmit server stopped")

    async def stop(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()

        self._server = None

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        line = await reader.readline()
        topic, _, scope = line.decode().rstrip().partition(" ")

        session = FileTransmitSession(topic, writer, self._write_timeout, scope or None)
        self._sessions.append(session)

        try:
            # Files published from now on are queued and only sent once the sender starts, so
            # the ack precedes them. Clients wait for it before triggering anything that
            # publishes files to them.
            writer.write(SUBSCRIBED_ACK)
            await writer.drain()
            session.start()

            if self._subscribe_handler:
                if inspect.iscoroutinefunction(self._subscribe_handler):
                    await self._subscribe_handler(session)
                else:
                    self._subscribe_handler(session)

            # The client sends control lines until it is well served and finished, which it
            # communicates by writing an eof.
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    # Longer than the stream limit; the reader stays usable
                    logger.warning("Ignoring an over-long control line on topic %s.", topic)
                    continue
                except ConnectionError as err:
                    # E.g. a client finished while frames were still on their way to it, which
                    # resets the connection
                    logger.info("Subscriber of topic %s disconnected: %r", topic, err)
                    break
                if not line.endswith(b"\n"):
                    break
                await self._handle_control_line(session, line.decode(errors="replace").strip())
        except Exception as err:
            logger.error(f"Exception occurred on topic {topic}: {err}")
        finally:
            self._sessions.remove(session)
            await session.close()
            if not writer.is_closing():
                writer.close()
                await writer.wait_closed()

            if self._unsubscribe_handler:
                if inspect.iscoroutinefunction(self._unsubscribe_handler):
                    await self._unsubscribe_handler(topic)
                else:
                    self._unsubscribe_handler(topic)

    async def _handle_control_line(self, session: FileTransmitSession, line: str) -> None:
        command, _, argument = line.partition(" ")
        if command == "sync" and argument and self._sync_request_handler:
            await self._sync_request_handler(session, argument)
        else:
            logger.warning("Ignoring control line %r on topic %s.", line, session.topic)


class FileTransmitClient:
    """A file transmit client that can be used to receive files from a server."""

    _last_read_at: int | None = None

    def __init__(self, host: str, port: int):
        self._host = host
        self._port = port
        self._writer: asyncio.StreamWriter | None = None

    async def subscribe(
        self,
        topic: str,
        file_received_handler: FileReceivedHandler,
        subscribed_handler: SubscribedHandler | None = None,
        synced_handler: SyncedHandler | None = None,
        scope: str | None = None,
    ):
        """Subscribes to a topic and receives all files that are published to this topic.

        The file_received_handler is called for each file that is received. It is passed the
        path to the file received. The handler should process the file, maybe move it to a
        new location or delete it afterward. If the file_received_handler returns True,
        the client will unsubscribe from the topic.
        The subscribed_handler is called once the server has registered the subscription,
        so that files published from then on reach this client.
        The synced_handler is called with the token of each answered `request_sync`, after
        all files the server sent before its answer.
        The scope names the part of the topic the client wants, for the server's subscribe
        handler (e.g. the receiver replays only the files of that series).
        The filename generator is called when the metadata is received and should return
        the filename to use for the file that is received. If no filename generator is
        set, the filename is randomly generated.
        """
        reader, writer = await asyncio.open_connection(self._host, self._port)

        # Send the topic to the server
        try:
            writer.write(f"{topic} {scope}\n".encode() if scope else f"{topic}\n".encode())
            await writer.drain()

            ack = await reader.readline()
            if ack != SUBSCRIBED_ACK:
                raise ConnectionError(f"File transmit server did not acknowledge topic {topic}.")

            self._writer = writer
            if subscribed_handler:
                subscribed_handler()

            # And wait for the server to send files regarding this topic
            while True:
                # Receive file size
                data = await reader.readexactly(4)
                file_size = struct.unpack("!I", data)[0]

                # Receive metadata
                metadata_bytes = await reader.readline()
                if not metadata_bytes.endswith(b"\n"):
                    raise asyncio.IncompleteReadError(metadata_bytes, None)
                metadata: Metadata = json.loads(metadata_bytes.decode().strip())

                if control := metadata.get("control"):
                    if control == "synced":
                        if synced_handler:
                            synced_handler(metadata["token"])
                    else:
                        logger.warning("Ignoring unknown control frame %r.", control)
                    continue

                # Created and opened without an await, so that wherever the subscription is
                # cancelled the file is closed and its name is known, as it may contain
                # patient data
                fd, file_name = tempfile.mkstemp()
                try:
                    file = open(fd, "wb")
                    try:
                        remaining_bytes = file_size
                        while remaining_bytes > 0:
                            chunk_size = min(remaining_bytes, BUFFER_SIZE)
                            # Raises IncompleteReadError if the server goes away mid-file
                            data = await reader.readexactly(chunk_size)
                            await asyncio.to_thread(file.write, data)
                            remaining_bytes -= len(data)
                    finally:
                        # Not in a thread: a cancelled wait for a thread that hasn't started
                        # yet cancels the work too, and asyncio.run cancels the subscription
                        # a second time when it ends the event loop while this cleans up
                        file.close()
                except BaseException:
                    # A failing removal must not replace the original error
                    with suppress(OSError):
                        Path(file_name).unlink()
                    raise

                # The file handler can report that no further files are needed by
                # returning True which stops reading further data from the server.
                finished = (
                    await file_received_handler(file_name, metadata)
                    if inspect.iscoroutinefunction(file_received_handler)
                    else file_received_handler(file_name, metadata)
                )
                if finished:
                    break
        finally:
            # No more sync requests once the connection is being closed
            self._writer = None

            # The client reports that it is well served and doesn't need any further
            # files by writing an eof, then closes the connection.
            try:
                writer.write_eof()
            except OSError:
                pass  # the connection may already be gone
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def request_sync(self, token: str) -> bool:
        """Ask the server to answer with `synced` once it sent everything it holds back.

        Returns False if the request could not be sent, because the subscription ended or the
        connection broke (which the running subscription reports itself).
        """
        if not self._writer:
            return False
        try:
            self._writer.write(f"sync {token}\n".encode())
            await self._writer.drain()
        except (ConnectionError, OSError, RuntimeError) as err:
            logger.debug("Could not send sync request %s: %s", token, err)
            return False
        return True
