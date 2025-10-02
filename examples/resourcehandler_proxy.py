# Cross-platform ResourceHandler + WebRequest example using wxPython
#
# This example demonstrates how to emulate RequestHandler.OnResourceResponse
# by intercepting requests via RequestHandler.GetResourceHandler() and serving
# the response using a custom ResourceHandler that internally performs a
# cef.WebRequest and streams the data back to Chromium.
#
# Platforms tested: Windows/Linux/macOS with wxPython 4.x and CEF Python v66+
#
# How to run:
#   python examples/resourcehandler_proxy.py
# It will open https://httpbin.org/anything which will be handled by the
# custom ResourceHandler, fetched via WebRequest, and streamed back.
#
# Notes:
# - Keep strong references to ResourceHandler and WebRequest/WebRequestClient
#   objects while the request is in-flight, otherwise callbacks won't fire.
# - This example focuses on clarity; production code should handle more
#   edge-cases (timeouts, errors, headers merging, etc.).

import os
import sys
import platform
import wx
from cefpython3 import cefpython as cef

WINDOWS = platform.system() == "Windows"
LINUX = platform.system() == "Linux"
MAC = platform.system() == "Darwin"

WIDTH, HEIGHT = 1000, 720


class ProxyWebRequestClient(object):
    """WebRequestClient that buffers response and notifies the associated
    ResourceHandler when headers/data are available."""
    def __init__(self, owner_handler):
        self.owner = owner_handler  # strong backref

    def OnDownloadProgress(self, web_request, current, total):
        # total may be -1 if unknown
        self.owner.on_download_progress(total)

    def OnDownloadData(self, web_request, data):
        # data is bytes
        self.owner.on_download_data(data)

    def OnRequestComplete(self, web_request):
        self.owner.on_request_complete()


class ProxyResourceHandler(object):
    """Implements ResourceHandler callbacks.

    Lifecycle:
    - ProcessRequest(request, callback): start WebRequest, store callback and
      call callback.Continue() when response headers are ready.
    - GetResponseHeaders(response, response_length_out, redirect_url_out): fill
      headers and length (or -1 if unknown).
    - ReadResponse(data_out, bytes_to_read, bytes_read_out, callback): stream
      bytes from internal buffer; if none available but request not done,
      store callback and call callback.Continue() later when data arrives.
    - Cancel(): cancel ongoing request.
    """

    def __init__(self, target_request):
        # Incoming intercepted request from Chromium
        self.incoming_request = target_request

        # WebRequest related
        self.web_request = None
        self.web_client = None

        # Response state
        self.response_headers_ready = False
        self.status_code = 200
        self.status_text = "OK"
        self.mime_type = "text/html"
        self.response_length = -1  # unknown length by default

        # Data buffering
        self.buffer = bytearray()
        self.read_pos = 0
        self.request_finished = False
        self.request_failed = False

        # Deferred callbacks from ResourceHandler
        self._process_callback = None
        self._read_callback = None

    # ResourceHandler API
    def ProcessRequest(self, request, callback):
        # Start a WebRequest mirroring the incoming_request
        self._process_callback = callback

        # Build a cef Request from the intercepted request
        out_req = cef.Request.CreateRequest()
        out_req.SetURL(self.incoming_request.GetUrl())
        out_req.SetMethod(self.incoming_request.GetMethod())

        # Copy headers if available
        try:
            hdr_map = self.incoming_request.GetHeaderMap()
            out_req.SetHeaderMap(hdr_map)
        except Exception:
            pass

        # Copy POST data if any
        try:
            post_data = self.incoming_request.GetPostData()
            if post_data:
                out_req.SetPostData(post_data)
        except Exception:
            pass

        # Start WebRequest
        self.web_client = ProxyWebRequestClient(self)
        self.web_request = cef.WebRequest.Create(out_req, self.web_client)

        # Return True to indicate we will provide the response
        return True

    def GetResponseHeaders(self, response, response_length_out, redirect_url_out):
        # Called after we call _process_callback.Continue()
        response.SetStatus(self.status_code)
        response.SetStatusText(self.status_text)
        response.SetMimeType(self.mime_type)

        # If we know length, set it; otherwise leave as -1 to stream
        response_length_out[0] = self.response_length

        # Optionally set response header map from the WebRequest response
        try:
            if self.web_request:
                wr_resp = self.web_request.GetResponse()
                if wr_resp:
                    response.SetHeaderMap(wr_resp.GetHeaderMap())
        except Exception:
            pass

    def ReadResponse(self, data_out, bytes_to_read, bytes_read_out, callback):
        # Serve data from buffer if available
        available = len(self.buffer) - self.read_pos
        if available > 0:
            n = min(bytes_to_read, available)
            chunk = self.buffer[self.read_pos:self.read_pos + n]
            data_out[0] = bytes(chunk)
            self.read_pos += n
            bytes_read_out[0] = n
            return True

        # No data available right now
        if not self.request_finished and not self.request_failed:
            # Store callback to resume later when new data arrives
            self._read_callback = callback
            bytes_read_out[0] = 0
            return True

        # Request finished and buffer drained -> signal completion
        bytes_read_out[0] = 0
        return False

    def CanGetCookie(self, cookie):
        return True

    def CanSetCookie(self, cookie):
        return True

    def Cancel(self):
        try:
            if self.web_request:
                self.web_request.Cancel()
        except Exception:
            pass
        self.request_failed = True

    # Methods called by WebRequestClient
    def on_download_progress(self, total):
        # total may be -1
        if total and total >= 0:
            self.response_length = int(total)

    def on_download_data(self, data):
        # First chunk -> we can fetch headers and signal Continue()
        if not self.response_headers_ready:
            self._prepare_headers()
        # Append data and wake any waiting ReadResponse
        self.buffer.extend(data)
        self._resume_read_if_waiting()

    def on_request_complete(self):
        if not self.response_headers_ready:
            self._prepare_headers()
        self.request_finished = True
        self._resume_read_if_waiting()

    # Helpers
    def _prepare_headers(self):
        self.response_headers_ready = True
        # Try to read status/mime from the WebRequest response
        try:
            if self.web_request:
                wr_resp = self.web_request.GetResponse()
                if wr_resp:
                    self.status_code = wr_resp.GetStatus()
                    self.status_text = wr_resp.GetStatusText()
                    mt = wr_resp.GetMimeType()
                    if mt:
                        self.mime_type = mt
        except Exception:
            pass
        # Continue the original ProcessRequest so CEF calls GetResponseHeaders
        if self._process_callback:
            cb, self._process_callback = self._process_callback, None
            cb.Continue()

    def _resume_read_if_waiting(self):
        if self._read_callback is not None:
            cb, self._read_callback = self._read_callback, None
            cb.Continue()


class ProxyRequestHandler(object):
    """Intercepts target URLs and returns ProxyResourceHandler for them.

    Adjust URL matching as needed. Here we intercept httpbin's /anything path.
    """

    TARGET_PREFIX = "https://httpbin.org/anything"

    def GetResourceHandler(self, browser, frame, request):
        url = request.GetUrl()
        if url.startswith(self.TARGET_PREFIX):
            # Create and keep a strong reference by attaching to browser user_data
            handler = ProxyResourceHandler(request)
            _attach_strong_handler_ref(browser, handler)
            return handler
        return None


def _attach_strong_handler_ref(browser, handler_obj):
    # Store refs on the browser to keep them alive during load
    data = getattr(browser, "_proxy_handlers", None)
    if data is None:
        data = []
        setattr(browser, "_proxy_handlers", data)
    data.append(handler_obj)


class MainFrame(wx.Frame):
    def __init__(self):
        wx.Frame.__init__(self, None, title="ResourceHandler + WebRequest example", size=(WIDTH, HEIGHT))
        self.browser = None

        if LINUX:
            cef.WindowUtils.InstallX11ErrorHandlers()

        panel = wx.Panel(self, style=wx.WANTS_CHARS)
        panel.Bind(wx.EVT_SIZE, self.on_size)

        self.Show()
        self.embed_browser(panel)

    def embed_browser(self, panel):
        window_info = cef.WindowInfo()
        (w, h) = panel.GetClientSize().Get()
        assert panel.GetHandle(), "Window handle not available"
        window_info.SetAsChild(panel.GetHandle(), [0, 0, w, h])
        self.browser = cef.CreateBrowserSync(window_info, url="https://httpbin.org/anything")
        self.browser.SetClientHandler(ProxyRequestHandler())

    def on_size(self, _):
        if not self.browser:
            return
        if WINDOWS:
            cef.WindowUtils.OnSize(self.GetHandle(), 0, 0, 0)
        elif LINUX:
            (x, y) = (0, 0)
            (width, height) = self.GetClientSize().Get()
            self.browser.SetBounds(x, y, width, height)
        self.browser.NotifyMoveOrResizeStarted()


def main():
    sys.excepthook = cef.ExceptHook
    settings = {}
    if MAC:
        settings["external_message_pump"] = True
    if WINDOWS:
        cef.DpiAware.EnableHighDpiSupport()
    cef.Initialize(settings=settings)

    app = wx.App(False)
    frame = MainFrame()

    # Timer-based message pump integration for wx
    timer = wx.Timer(frame)
    frame.Bind(wx.EVT_TIMER, lambda evt: cef.MessageLoopWork(), timer)
    timer.Start(10)

    app.MainLoop()

    if not MAC:
        cef.Shutdown()


if __name__ == "__main__":
    main()
