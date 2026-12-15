# Example: encrypted nested files in multipart archives, with Basic auth

This example is a client. It reads multipart archives from a web server that needs a login.
Each archive holds a nested encrypted file. The example contains no server code.

## What the example does

The client does these steps for each remote file:

1. It reads the part URLs that you give with one `--remote` option.
2. It uses `order_parts` to put the parts in archive order.
3. It sends a HEAD request with the Basic auth header for each part, to get the sizes.
4. It makes ONE `RemoteFileSpec` with one `Part` for each URL.
5. It opens the spec. `HttpFetcher` sends the same Basic header with each Range request.
6. It prints the leaf list. The nested encrypted file `sample/log.tar.gz.enc` gives these leaves:
   `sample/log.tar.gz/app.log` and `sample/log.tar.gz/sys.log`.
7. It reads two of these leaves and prints the first line of each.
8. It makes a plain copy of one leaf with `materialize`.

The class `AesGcmDecryptor` decrypts `sample/log.tar.gz.enc`. The library then opens the plain
`sample/log.tar.gz` and stores the files in it as leaves. This is a copy of the class in the example
`encrypted-files-with-basic-auth`, so this example stands alone.

## How the parts map to one spec

A multipart archive is one remote file. The parts, joined in order, are the archive.
The spec has one `Part(url, size)` for each part, and `size_in_bytes` is the sum of the sizes.
The library reads all parts as one byte space: part 2 starts at the byte after the last byte of part 1.

The order of the parts matters. If the order is wrong, the offsets are wrong and the archive cannot be read.
Use `order_parts(names)` to get the correct order:

- For a raw split, the order is `x.7z.001`, `x.7z.002`.
- For a spanned zip, the order is `x.z01`, `x.z02`, and `x.zip` is last.
  A normal sort puts `x.zip` first, which is wrong.

The client calls `order_parts`, so you can give the URLs in any order.
`order_parts` raises `ValueError` if a part is missing or if the names are not one set.

## What the server must give

The server must support HTTP Range requests. It must answer a Range request with a `206` response.
It must answer a HEAD request with `Content-Length`.
It must answer `401` when the Basic credentials are missing or wrong.
Use a web server that supports Range requests, for example nginx or Caddy.

The server must hold the parts of two archives, for example:

- `bundle.7z.001` and `bundle.7z.002`: a raw split 7z.
- `pack.z01` and `pack.zip`: a spanned zip.

Each archive must hold the file `sample/log.tar.gz.enc` and can hold other plain files.

### How to make the files

1. Make a folder `sample` with a `log.tar.gz` file in it. The `.tar.gz` file holds some log files.
2. Encrypt `sample/log.tar.gz` with AES-256-GCM into `sample/log.tar.gz.enc`. Remove `sample/log.tar.gz`.
3. For the raw split 7z, make the archive in volumes:

   ```sh
   7z a -v50k bundle.7z sample
   ```

   This gives `bundle.7z.001`, `bundle.7z.002`, and so on.
   Make sure the archive is bigger than 50k, so that there are at least two parts.
   You can also make one `bundle.7z` and cut its bytes in two files with `split`. Name the files `.001` and `.002`.
4. For the spanned zip, use Info-ZIP. The smallest split size is 64k:

   ```sh
   zip -s 64k -r pack.zip sample
   ```

   This gives `pack.z01` and `pack.zip`. Make sure the data is big enough to need two parts.
5. Put the files in the folder that the server serves.

## The .enc format

Each `.enc` file has this format, with AES-256-GCM:

1. A nonce of 12 bytes.
2. The ciphertext.
3. A tag of 16 bytes.

The key is 32 bytes. Give it to the client in hex (64 characters).

WARNING: Do not use this example key handling in production. The key is on the command line or in the environment.
Other users of the computer can read it.

## How to run

1. Install `uv`.
2. Start your web server with Basic auth. Serve the folder that has the parts.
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

6. Start the client. Use one `--remote` option for each remote file. Replace the host, the port and the user:

   ```sh
   uv run src/main.py --user demo --cache cache \
       --remote http://localhost:8000/bundle.7z.001 http://localhost:8000/bundle.7z.002 \
       --remote http://localhost:8000/pack.z01 http://localhost:8000/pack.zip
   ```

7. Read the output. The leaf list shows the entry paths below `sample/log.tar.gz/`.

You can use `--password` and `--key` in place of the environment variables.

## Notes

- The `.gitignore` of this example ignores `.venv/`, `cache/` and `uv.lock`.
  The `uv.lock` file is not kept in the repository.
- The `pyproject.toml` file uses the library from `../..` as an editable path source.
