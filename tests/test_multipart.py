import os
import random
import unittest

from app.multipart import MultipartError, NotMultipart, StreamingMultipart, extract_boundary

B = b"Memora-1234"


class ListSink:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.aborted = False

    def write(self, data):
        self.data += data

    def close(self):
        self.closed = True

    def abort(self):
        self.aborted = True


def build(meta: bytes, audio: bytes, filename: bytes = b"a.m4a") -> bytes:
    return (
        b"--" + B + b'\r\nContent-Disposition: form-data; name="metadata"\r\n'
        b"Content-Type: application/json\r\n\r\n" + meta + b"\r\n--" + B
        + b'\r\nContent-Disposition: form-data; name="audio"; filename="' + filename + b'"\r\n'
        b"Content-Type: audio/mp4\r\n\r\n" + audio + b"\r\n--" + B + b"--\r\n"
    )


def run(body: bytes, sizes) -> tuple[dict, dict]:
    sinks, heads = {}, {}

    def open_part(h):
        sinks[h.name] = ListSink()
        heads[h.name] = h
        return sinks[h.name]

    parser = StreamingMultipart(B, open_part)
    i = 0
    for n in sizes:
        if i >= len(body):
            break
        parser.feed(body[i : i + n])
        i += n
    if i < len(body):
        parser.feed(body[i:])
    parser.finish()
    return sinks, heads


class StreamingMultipartTest(unittest.TestCase):
    def test_split_anywhere_including_byte_by_byte(self):
        rnd = random.Random(7)
        # contenuto con "quasi-delimitatori" per mettere alla prova la ricerca a cavallo dei pezzi
        audio = os.urandom(4000) + b"\r\n--Memora-123" + b"x" * 40 + b"\r\n--Memor" + b"y" * 10 + b"\r\n"
        meta = b'{"id":"x"}'
        body = build(meta, audio)
        for trial in range(200):
            sizes = iter(lambda: 1 if trial == 0 else rnd.randint(1, 600), None)
            sinks, heads = run(body, sizes)
            self.assertEqual(bytes(sinks["metadata"].data), meta)
            self.assertEqual(bytes(sinks["audio"].data), audio)
            self.assertTrue(sinks["audio"].closed)
            self.assertEqual(heads["audio"].content_type, "audio/mp4")

    def test_empty_audio_part(self):
        sinks, _ = run(build(b"{}", b""), [10_000])
        self.assertEqual(bytes(sinks["audio"].data), b"")

    def test_preamble_and_epilogue_ignored(self):
        body = b"ciao preambolo\r\n" + build(b"{}", b"abc") + b"epilogo qualsiasi"
        sinks, _ = run(body, [13, 13, 13])
        self.assertEqual(bytes(sinks["audio"].data), b"abc")

    def test_hostile_filename_is_just_data(self):
        _, heads = run(build(b"{}", b"abc", b"../../etc/passwd\x00.m4a"), [50])
        self.assertEqual(heads["audio"].filename, "../../etc/passwd\x00.m4a")

    def test_truncated_body_raises_and_aborts_sink(self):
        body = build(b"{}", b"abcdef" * 100)[:-200]
        sinks = {}

        def open_part(h):
            sinks[h.name] = ListSink()
            return sinks[h.name]

        parser = StreamingMultipart(B, open_part)
        parser.feed(body)
        with self.assertRaises(MultipartError):
            parser.finish()
        self.assertTrue(sinks["audio"].aborted)
        self.assertFalse(sinks["audio"].closed)

    def test_garbage_after_delimiter(self):
        parser = StreamingMultipart(B, lambda h: ListSink())
        with self.assertRaises(MultipartError):
            parser.feed(b"--" + B + b"XX\r\n")

    def test_header_block_too_large(self):
        parser = StreamingMultipart(B, lambda h: ListSink(), max_header_bytes=256)
        with self.assertRaises(MultipartError):
            parser.feed(b"--" + B + b"\r\n" + b"X-Junk: " + b"a" * 1000)

    def test_missing_content_disposition(self):
        parser = StreamingMultipart(B, lambda h: ListSink())
        with self.assertRaises(MultipartError):
            parser.feed(b"--" + B + b"\r\nContent-Type: text/plain\r\n\r\nzzz\r\n--" + B + b"--")

    def test_too_many_parts(self):
        parser = StreamingMultipart(B, lambda h: ListSink(), max_parts=2)
        part = b'\r\nContent-Disposition: form-data; name="p"\r\n\r\nx\r\n--' + B
        with self.assertRaises(MultipartError):
            parser.feed(b"--" + B + part + part + part + b"--")

    def test_extract_boundary(self):
        self.assertEqual(extract_boundary("multipart/form-data; boundary=Memora-abc"), b"Memora-abc")
        self.assertEqual(extract_boundary('multipart/form-data; boundary="Memora-abc"; charset=utf-8'), b"Memora-abc")
        with self.assertRaises(NotMultipart):
            extract_boundary("application/json")
        with self.assertRaises(MultipartError):
            extract_boundary("multipart/form-data")
        with self.assertRaises(MultipartError):
            extract_boundary("multipart/form-data; boundary=" + "a" * 100)


if __name__ == "__main__":
    unittest.main()
