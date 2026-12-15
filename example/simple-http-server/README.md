# Example: simple HTTP server

This example is a client. It reads remote files from a web server with the `remotefilesystem` library.
It contains no server code.

## What the example does

The client does these steps for each URL on the command line:

1. It sends a HEAD request (with `httpx`) to get the size and the `Last-Modified` date.
2. It makes a `RemoteFileSpec`. The id is the sha256 of the URL. The version comes from `Last-Modified`, or it is 1.
3. It opens the spec with `RemoteFileSystem` and `HttpFetcher`. The callback prints each event.
4. For a `.zip` or `.7z` file, it reads two leaves by entry path and prints the first lines.
5. It makes a plain copy of one leaf with `materialize`.
6. For a normal file (`.txt`, `.mp4`), it shows that the file is a remote file with one leaf.
   The entry path of that leaf is the file name.
7. It closes the handles, the threads and the fetcher.

## What the server must give

The server must support HTTP Range requests. It must answer a Range request with a `206` response.
It must also answer a HEAD request with `Content-Length`.
Use a web server that supports Range requests, for example nginx or Caddy.

The client expects these files, or similar files:

- `logs.zip`: a few text files in folders.
- `logs.7z`: the same kind of content.
- `notes.txt`: a text file.
- `clip.mp4`: any binary file. The library does not decode video. A stand-in of random bytes is enough.

This server needs no login and no encryption.

## How to run

1. Install `uv`.
2. Start your web server. Serve a folder that has the files above.
3. Open a terminal in this folder.
4. Install the dependencies:

   ```sh
   uv sync
   ```

5. Start the client. Replace the host and port with the address of your server:

   ```sh
   uv run src/main.py --cache cache \
       http://localhost:8000/logs.zip http://localhost:8000/logs.7z \
       http://localhost:8000/notes.txt http://localhost:8000/clip.mp4
   ```

6. Read the output. Each remote file shows its events, its leaves and the first lines of some leaves.
7. Run the command again. The cache is complete, so the client does not download the files again.

The `--cache` option sets the cache folder. The default is `cache` in the current folder.

## Notes

- The `.gitignore` of this example ignores `.venv/`, `cache/` and `uv.lock`.
  The `uv.lock` file is not kept in the repository.
- The `pyproject.toml` file uses the library from `../..` as an editable path source.
