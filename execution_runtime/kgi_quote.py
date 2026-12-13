"""Compatibility seam for the TW/US WebSocket clients in KGI SuperPy 2.1.0."""

from importlib.metadata import version
from threading import RLock

from execution.validation import require


class _ReconnectStopped(BaseException):
    """Unwind the vendor retry loop through its finally block on manual stop."""


def enable_reconnect(quote, *, market="TW"):
    # The public facade hardcodes False for the shared PRoboQuoteAPI. Configure
    # only the already-owned client for this market before first subscription.
    if not type(quote).__module__.startswith("kgisuperpy."):
        return False
    require(market in {"TW", "US"}, "KGI_QUOTE_MARKET_UNSUPPORTED")
    require(version("kgisuperpy") == "2.1.0", f"KGI_{market}_QUOTE_RECONNECT_SDK_UNSUPPORTED")
    client = getattr(getattr(quote, "_api", None), "_marketdata_client", None)
    client_type = type(client)
    # The installed Cython module exports both concrete subclasses as "quote".
    require((client_type.__module__, client_type.__name__) == ("quote", market + "StockMarketDataClient")
            and any((base.__module__, base.__name__) ==
                    ("kgisuperpy.marketdata.quote_data.basic_quote", "MarketDataClient")
                    for base in client_type.__mro__[1:]), f"KGI_{market}_QUOTE_RECONNECT_LAYOUT_UNSUPPORTED")
    socket = getattr(client, "_MarketDataClient__wsclient", None)
    require(hasattr(client, "_auto_reconnect_when_disconnected")
            and hasattr(socket, "_ws_app")
            and all(callable(getattr(socket, name, None))
                    for name in ("reconnect", "disconnect", "_on_open", "_on_message")),
            f"KGI_{market}_QUOTE_RECONNECT_LAYOUT_UNSUPPORTED")

    disconnect = client.disconnect
    reconnect = socket.reconnect
    subscribe = client._subscribe_websocket
    worker = client.reconnect_worker
    lifecycle = RLock()
    stopped = False
    replay = (0, "IDLE")

    def replay_status():
        # Local state only. In particular, do not query subscriptions here.
        serial, state = replay
        if stopped:
            return serial, "STOPPED"
        if client._no_permission_subscriptions_flag:
            return serial, "REJECTED"
        if client._reconnecting or state == "PENDING":
            return serial, "PENDING"
        if state != "FAILED" and not socket.connected:
            return serial, "DISCONNECTED"
        return serial, state

    def stop():
        nonlocal stopped
        with lifecycle:
            stopped = True
            try:
                return disconnect()
            finally:
                # Vendor disconnect skips transport close until STOMP CONNECTED.
                if socket._ws_app is not None:
                    socket.disconnect()

    def guard_transport(callback):
        def receive(app, *args):
            with lifecycle:
                if stopped or app is not socket._ws_app:
                    # A handshake already in flight can arrive after close.
                    app.close()
                    return
                return callback(app, *args)
        return receive

    def reconnect_if_active(*args, **kwargs):
        with lifecycle:
            if stopped:
                raise _ReconnectStopped()
            return reconnect(*args, **kwargs)

    def subscribe_if_active(destination, sub_id, auto_subscribe=False):
        nonlocal stopped
        with lifecycle:
            if client._no_permission_subscriptions_flag:
                return False
            if stopped:
                if auto_subscribe:
                    raise _ReconnectStopped()
                # The SDK also disconnects when the last symbol is removed.
                # A later explicit subscription can reopen it once the old
                # worker has unwound. Do not clear the vendor's manual latch.
                if client._reconnecting:
                    return False
                stopped = False
            if auto_subscribe:
                return subscribe(destination, sub_id, True)
            if client._reconnecting or replay[1] == "PENDING":
                return False
        return subscribe(destination, sub_id)

    def run_vendor_worker():
        nonlocal replay
        replay = (replay[0] + 1, "PENDING")
        try:
            with lifecycle:
                if stopped:
                    return
            worker()
        except _ReconnectStopped:
            pass
        finally:
            with lifecycle, client._manual_disconnect_lock:
                if stopped or client._manual_disconnect:
                    # The vendor can return on manual stop before its finally.
                    with client._reconnect_lock:
                        client._reconnecting = False
                replay = (replay[0], "COMPLETE" if socket.connected else "FAILED")

    socket.reconnect = reconnect_if_active
    socket._on_open = guard_transport(socket._on_open)
    socket._on_message = guard_transport(socket._on_message)
    client._subscribe_websocket = subscribe_if_active
    client.reconnect_worker = run_vendor_worker
    client.disconnect = stop
    client._auto_reconnect_when_disconnected = True
    return replay_status
