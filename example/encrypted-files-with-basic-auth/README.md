# Example: encrypted files with Basic auth

This example is a client. It reads encrypted remote files from a web server that needs a login.
It contains no server code.

## What the example does

The client does these steps for each URL on the command line:

1. It builds an `Authorization: Basic ...` header from the user and the password.
2. It sends a HEAD request with this header, to get the size and the date.
3. It makes a `RemoteFileSpec` and opens it. `HttpFetcher` sends the same header with each Range request.
4. It reads each leaf and prints the first bytes.

The class `AesGcmDecryptor` (a `FileDecryptor`) decrypts the files:

- `plain_name` removes `.enc` from a file name. A name without `.enc` is not encrypted.
- `decryption` gives a stream. It holds back the last 16 bytes. The `finish` method checks the tag.
- `random_access` gives a `RandomAccessDecryption` with `size` and `read`. It uses `read_cipher`.

The client decrypts both a top-level `.enc` file (for example `notes.txt.enc`)
and a nested `.enc` entry (for example `secret/report.txt.enc` in `logs.zip`).
The library uses the plain name as the entry path: `notes.txt` and `secret/report.txt`.

## What the server must give

The server must support HTTP Range requests. It must answer a Range request with a `206` response.
It must answer a HEAD request with `Content-Length`.
It must answer `401` when the Basic credentials are missing or wrong.
Use a web server that supports Range requests, for example nginx or Caddy.

The client expects these files, or similar files:

- `notes.txt.enc`, `clip.mp4.enc` and `logs.7z.enc`: encrypted files.
- `logs.zip`: a zip file with a nested encrypted entry, for example `secret/report.txt.enc`.

Each `.enc` file has this format, with AES-256-GCM:

1. A nonce of 12 bytes.
2. The ciphertext.
3. A tag of 16 bytes.

The key is 32 bytes. Give it to the client in hex (64 characters).

WARNING: Do not use this example key handling in production. The key is on the command line or in the environment.
Other users of the computer can read it.

## How to run

1. Install `uv`.
2. Start your web server with Basic auth. Serve a folder that has the files above.
3. Open a terminal in this folder.
4. Install the dependencies:

   ```sh
   uv sync
   ```

5. Set the password and the key in the environment:

   ```sh
   export RFS_PASSWORD='your-password'
   export RFS_KEY='your-64-hex-characters'
   ```

6. Start the client. Replace the host, the port and the user:

   ```sh
   uv run src/main.py --user demo --cache cache \
       http://localhost:8000/notes.txt.enc http://localhost:8000/clip.mp4.enc \
       http://localhost:8000/logs.7z.enc http://localhost:8000/logs.zip
   ```

7. Read the output. The leaf names have no `.enc`. The text is the plain text.

You can use `--password` and `--key` in place of the environment variables.

## Show a wrong key

1. Add the `--wrong-key` option to the command. It changes one bit of the key.
2. Read the output. The library does not store a file that is not authentic.
3. For `notes.txt.enc`, you see a `PartFailed` event and an `EntryFailed` event. The read raises `EntryUnavailable`.
4. For `logs.zip`, you see an `EntryFailed` event for `secret/report.txt`. The other entries stay readable.

A wrong password gives a `401` answer. The client prints the HTTP error.

## Notes

- The `.gitignore` of this example ignores `.venv/`, `cache/` and `uv.lock`.
  The `uv.lock` file is not kept in the repository.
- The `pyproject.toml` file uses the library from `../..` as an editable path source.
