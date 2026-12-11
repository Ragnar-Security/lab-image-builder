"""Documents both lab-values receivers (guest/lab-values on Linux,
guest/lab-values.ps1 on Windows) must accept or refuse alike. Plain data, so
the Windows-only and the POSIX-only test modules can both import it."""

DOC = b'{"schema":1,"deployment_id":"d-1","machine":"web","values":{"flag":"F{x}"}}'

VALID = {
    "minimal": b'{"schema":1,"deployment_id":"d","values":{}}',
    "whitespace-escapes-numbers": (
        b' \t\r\n{ "values" : { "a" : [1, -2.5e+3, 0.0, 1E9, true, false, null, {"b": []}] },\r\n'
        b'  "deployment_id" : "x\\"y\\\\z\\/\\b\\f\\n\\r\\t\\u00e9\\uD83D\\uDE00", "schema" : 1 }\n'),
    "extra-keys": b'{"schema":1,"deployment_id":"","machine":"m","extra":{"k":"v"},"values":{"flag":"F{a b}"}}',
    "nested-keys-free": b'{"schema":1,"deployment_id":"d","values":{"Schema":2,"schema":"x","dup":1,"dup":2}}',
    # JSON needs no escape for DEL, and Python's json.dumps writes it raw.
    "delete-character": b'{"schema":1,"deployment_id":"d\x7f","values":{}}',
    # 64 levels: the top-level object, "values" and 62 arrays.
    "depth-64": b'{"schema":1,"deployment_id":"d","values":{"a":' + b'[' * 62 + b']' * 62 + b'}}',
}

INVALID = {
    "not-json": b"flag=F{x}",
    "truncated": DOC[:-1],
    "truncated-in-string": DOC[:40],
    "trailing-garbage": DOC + b"x",
    "two-documents": DOC + DOC,
    "trailing-comma": b'{"schema":1,"deployment_id":"d","values":{},}',
    "single-quotes": b"{'schema':1,'deployment_id':'d','values':{}}",
    "unquoted-key": b'{schema:1,"deployment_id":"d","values":{}}',
    "missing-schema": b'{"deployment_id":"d","values":{}}',
    "missing-deployment-id": b'{"schema":1,"values":{}}',
    "missing-values": b'{"schema":1,"deployment_id":"d"}',
    "schema-2": b'{"schema":2,"deployment_id":"d","values":{}}',
    "schema-string": b'{"schema":"1","deployment_id":"d","values":{}}',
    "schema-float": b'{"schema":1.0,"deployment_id":"d","values":{}}',
    "schema-case": b'{"Schema":1,"deployment_id":"d","values":{}}',
    "deployment-id-number": b'{"schema":1,"deployment_id":7,"values":{}}',
    "deployment-id-null": b'{"schema":1,"deployment_id":null,"values":{}}',
    # A nested key of the same name must not stand in for the top-level one.
    "values-array-shadowed": b'{"schema":1,"deployment_id":"d","values":[],"x":{"values":{}}}',
    "values-array": b'{"schema":1,"deployment_id":"d","values":[]}',
    "values-string": b'{"schema":1,"deployment_id":"d","values":"F{x}"}',
    "top-level-array": b'[{"schema":1,"deployment_id":"d","values":{}}]',
    "duplicate-top-level-key": b'{"schema":1,"deployment_id":"d","values":{},"schema":2}',
    "escaped-top-level-key": b'{"sch\\u0065ma":1,"schema":1,"deployment_id":"d","values":{}}',
    "leading-zero": b'{"schema":01,"deployment_id":"d","values":{}}',
    "bad-escape": b'{"schema":1,"deployment_id":"d\\x","values":{}}',
    "short-unicode-escape": b'{"schema":1,"deployment_id":"\\u12","values":{}}',
    "raw-tab-in-string": b'{"schema":1,"deployment_id":"a\tb","values":{}}',
    "raw-newline-in-string": b'{"schema":1,"deployment_id":"a\nb","values":{}}',
    "nul-byte": b'{"schema":1,"deployment_id":"d\x00","values":{}}',
    "nul-after-document": DOC + b"\x00",
    "latin-1-byte": b'{"schema":1,"deployment_id":"d\xe9","values":{}}',
    "utf-8": '{"schema":1,"deployment_id":"d\u00e9","values":{}}'.encode(),
    "control-character": b'{"schema":1,"deployment_id":"d","values":{}}\x01',
    "too-deep": b'{"schema":1,"deployment_id":"d","values":{"a":' + b'[' * 63 + b']' * 63 + b'}}',
    "unclosed-array": b'{"schema":1,"deployment_id":"d","values":{"a":[1,2}}',
    "bare-minus": b'{"schema":1,"deployment_id":"d","values":{"a":-}}',
    "fraction-without-digits": b'{"schema":1,"deployment_id":"d","values":{"a":1.}}',
    "word": b'{"schema":1,"deployment_id":"d","values":{"a":True}}',
    "whitespace-only": b" \n",
    "empty": b"",
}


def padded(total: int) -> bytes:
    """A valid document of exactly `total` bytes."""
    head = b'{"schema":1,"deployment_id":"d","values":{"pad":"'
    tail = b'"}}'
    return head + b"p" * (total - len(head) - len(tail)) + tail
