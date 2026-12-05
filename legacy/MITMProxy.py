from mitmproxy import http

def request(flow: http.HTTPFlow) -> None:
    if ".mp4" in flow.request.pretty_url or ".m3u8" in flow.request.pretty_url:
        print("Video Request URL:", flow.request.pretty_url)

def response(flow: http.HTTPFlow) -> None:
    if ".mp4" in flow.request.pretty_url or ".m3u8" in flow.request.pretty_url:
        print("Video Response Size:", len(flow.response.content), "bytes")
