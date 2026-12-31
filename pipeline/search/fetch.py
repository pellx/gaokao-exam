"""Download only the text tower of the official Jina Omni Small retrieval checkpoint."""
import concurrent.futures
import json
import shutil
import struct
import subprocess
from pathlib import Path

REPO = "jinaai/jina-embeddings-v5-omni-small-retrieval"
REV = "58256d75e5faffb840ea24ae7015570990f0d747"
TARGET = Path(__file__).resolve().parents[1] / "models" / "jina-omni-small-retrieval"


def download(name, filename, start=None, end=None):
    path = TARGET / filename
    count = None if start is None else end - start
    if path.exists() and path.stat().st_size and (count is None or path.stat().st_size == count):
        return path
    url = f"https://huggingface.co/{REPO}/resolve/{REV}/{name}"
    options = []
    tmp = path.with_suffix(path.suffix + ".tmp")
    if count is not None:
        url += f"?download=true&part={start}"
        options = ["--range", f"{start}-{end - 1}", "--max-filesize", str(count)]
    proc = subprocess.run(["curl.exe" if shutil.which("curl.exe") else "curl", "-fsSL", "--retry", "4",
                           "--max-time", "240", "-o", str(tmp), "-w", "%{http_code}", *options, url],
                          stdout=subprocess.PIPE, check=True)
    if count is not None and (proc.stdout != b"206" or tmp.stat().st_size != count):
        raise ValueError(f"Invalid partial response at {start}")
    tmp.replace(path)
    return path


def main():
    TARGET.mkdir(parents=True, exist_ok=True)
    for filename in ["config.json", "tokenizer.json"]:
        download(filename, filename)
    out = TARGET / "text.safetensors"
    if out.exists():
        print(out)
        return
    header = download("model.safetensors", "header.bin", 0, 350001).read_bytes()
    size = struct.unpack("<Q", header[:8])[0]
    offset = size + 8
    entries = json.loads(header[8:offset])
    tensors = {k.removeprefix("language_model."): v for k, v in entries.items()
               if k.startswith("language_model.")}
    ranges = sorted(v["data_offsets"] for v in tensors.values())
    assert len(tensors) == 310 and all(a[1] == b[0] for a, b in zip(ranges, ranges[1:]))
    lo, hi = ranges[0][0], ranges[-1][1]
    for item in tensors.values():
        item["data_offsets"] = [x - lo for x in item["data_offsets"]]
    meta = json.dumps(tensors, separators=(",", ":")).encode()
    meta += b" " * (-len(meta) % 8)
    step = 32 * 1024 * 1024
    starts = list(range(lo, hi, step))

    def part(start):
        return download("model.safetensors", f"part-{start}.bin", offset + start,
                        offset + min(start + step, hi))

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        chunks = list(pool.map(part, starts))
    tmp = out.with_suffix(".tmp")
    with tmp.open("wb") as stream:
        stream.write(struct.pack("<Q", len(meta)))
        stream.write(meta)
        for chunk in chunks:
            with chunk.open("rb") as src:
                shutil.copyfileobj(src, stream)
    assert tmp.stat().st_size == hi - lo + 8 + len(meta)
    tmp.replace(out)
    for chunk in chunks:
        chunk.unlink()
    print(out, out.stat().st_size)


if __name__ == "__main__":
    main()

