# Share links: the Worker

Plexiac can give out a link to a saved GIF, video or picture. It is off until you set it up, and when it is on the
app still serves nothing to the internet. The app **uploads** the one file you ask for to a storage bucket you own.
This Worker serves that bucket. Nothing from the internet reaches the app or the machine it runs on.

```
Plexiac  --(upload, from inside your network)-->  private bucket  <--(read only)--  Worker  <--  anyone with the link
```

`links-worker.js` is the whole Worker. It reads one bucket and does nothing else:

- `GET` or `HEAD` of `/<name>.<ext>` plays the file, with range requests, so a chat preview and a video seek work.
- `/` redirects to a page you choose (`HOME`). `/robots.txt` asks crawlers to stay out.
- Every other address, and every other method, gets the same `404 Not found`, byte for byte. It never lists the
  bucket and never writes to it.

## What a link exposes

One file, to anyone who has the address, until you remove the piece from Saved. Removing the piece deletes the file
from the bucket, and the link stops working. A link is made only when you press **Copy link** on a saved GIF or video, or on a GIF just made in the editor; saving
never uploads. A link also ends when Saved removes the piece by itself to make room (the automatic clean-up), because
every removal queues the file for deletion in the same step; the bucket is then asked in the background. The address holds two random words and eight random characters (about 2^66 possible names), made with
the system's secure random generator and never from the piece's id, title, time or content, so nobody can work one
out from another. Anyone you give an address to can pass it on.

## Set-up with Cloudflare R2 and Workers (the worked example)

Other S3-compatible stores and hosts work the same way. The names below are examples; use your own.

1. **A private bucket.** Create an R2 bucket, for example `example-links`. Leave public access off and do not turn
   on the bucket's own public address.
2. **A key for that bucket only.** Create an API token with **Object Read & Write** for that one bucket. Keep the
   access key ID, the secret key and the bucket's S3 address (`https://<account id>.r2.cloudflarestorage.com`).
3. **The Worker.** Deploy `links-worker.js` with the bucket bound as `BUCKET` and a variable `HOME` set to the page
   the bare address should redirect to. A `wrangler.toml` for it:

   ```toml
   name = "links"
   main = "links-worker.js"
   compatibility_date = "2026-12-01"
   workers_dev = false          # no public workers.dev address
   preview_urls = false

   [[r2_buckets]]
   binding = "BUCKET"
   bucket_name = "example-links"

   [vars]
   HOME = "https://project.example/"

   [[routes]]
   pattern = "links.example"
   custom_domain = true
   ```

4. **The domain.** Serve the Worker on its own name (`links.example`), not on a name that is also used for anything
   else. The name is only for links; it is a separate setting from the web address you reach Plexiac on.
5. **HTTPS only.** Turn on "Always use HTTPS" for that name and, if you like, HSTS. Plexiac accepts only `https://`
   addresses for the bucket and for the public address.
6. **A rate limit.** Add a rate limiting rule for the host (for example, a few hundred requests a minute per address)
   so a crawler cannot run up your bill.
7. **In Plexiac.** Open **Settings, Web address** and fill in the **Links** part: the bucket address, the bucket
   name, the access key, the secret key and the public address (`https://links.example`). All five must be filled in
   before the **Copy link** button appears. The secret is stored but never shown again; leave the box empty to keep it.

If you change the bucket, its address or the public address later, links made before the change stay where they
were uploaded: the next **Copy link** uploads the file again to the new bucket under a new name, and the old objects
are yours to empty from the old bucket. A file over 100 MB is not shared.

To stop sharing everything at once, empty the bucket, or take the key away. To stop one link, remove its piece.

One thing to know when you set this up. Plexiac keeps the secret key in its database in plain text (it has to sign
requests with it), so a backup of the data folder holds the key: keep those backups private.

A removed piece's link stops working once its object has been deleted. That happens in the background, within moments,
when the bucket answers. A copy already fetched can still be served from a cache for up to about 5 minutes, and for
longer in a browser that already holds it. If the bucket cannot be reached, the link keeps working until it can.

## Word list

The two words come from the EFF long wordlist for passphrases (7,776 words; 7,775 once the dash of "yo-yo" is dropped and it meets "yoyo"), copyright Electronic Frontier Foundation,
licensed under Creative Commons Attribution (CC BY), in `src/plexiac/media/data/eff_large_wordlist.txt` and
credited in the `NOTICE` file.
