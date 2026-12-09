"""Wake the existing single mail ingester on IMAP EXISTS, with its timer as fallback."""
import logging
import re
import select
import threading
import time

log = logging.getLogger(__name__)


def idle(conn, arrived, stop):
    ok, offered = conn.capability()  # some servers advertise IDLE only after login
    if ok != 'OK' or b'IDLE' not in b' '.join(offered).upper().split():
        raise ValueError('IDLE unsupported')
    if conn.select('INBOX', readonly=True)[0] != 'OK':
        raise ValueError('INBOX unavailable')
    tag = b'DANIDLE'
    conn.send(tag + b' IDLE\r\n')
    while True:
        line = conn.readline()
        if line.startswith(b'+'):
            break
        if not line or not line.startswith(b'*'):
            raise ValueError('IDLE refused')
        if re.match(rb'^\* \d+ EXISTS\b', line):
            arrived()
    # Bridge changes between the initial fetch and registration.
    arrived()
    deadline = time.monotonic() + 25 * 60
    while not stop.is_set() and time.monotonic() < deadline:
        if conn.sock.pending() or select.select([conn.sock], [], [], 3)[0]:
            line = conn.readline()
            if not line or line.startswith(b'* BYE') or line.startswith(tag):
                break
            if re.match(rb'^\* \d+ EXISTS\b', line):
                arrived()


def listen(open_box, arrived, stop):
    delay = 30
    while not stop.is_set():
        conn = None
        try:
            conn = open_box()
            conn.sock.settimeout(25)
            idle(conn, arrived, stop)
            delay = 30
        except ValueError:
            return  # still covered by the scheduled fetch
        except Exception as exc:
            log.warning('mail arrival listener: %s', type(exc).__name__)
            delay = min(900, delay * 2)
        finally:
            if conn is not None:
                try:
                    conn.shutdown()
                except OSError:
                    pass
        stop.wait(delay)


def start(loop, wake, stop):
    from functools import partial
    from app.services import imap_email_service as mail, inbox
    if inbox.enabled() and inbox.users():
        boxes = [partial(inbox._login, b) for uid in inbox.users() for b in inbox.settings(uid).get('mailboxes', [])]
    else:
        boxes = [partial(mail.connect_mailbox, key) for key in mail.PROVIDERS if mail.mailbox_address(key)]
    for opener in boxes:
        threading.Thread(target=listen, args=(opener, lambda: loop.call_soon_threadsafe(wake.set), stop),
                         name='mail-arrival', daemon=True).start()
