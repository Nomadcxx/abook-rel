# abook release uploader

Turns a book title and local audiobook files into a Usenet release and an abook forum post under your own account. The headless `uploader.py` runs the whole job. The desktop app uses the same code.

## Requirements

- Python 3.12 or newer and the one runtime dependency pinned in `requirements.txt` (`python3 -m pip install -r requirements.txt`).
- A secure credential store: Windows Credential Manager, or Secret Service on Linux (GNOME Keyring or KWallet, unlocked). The uploader refuses plaintext or missing stores.
- FFprobe, 7-Zip, par2 and [Nyuu 0.4.2](https://github.com/animetosho/Nyuu/releases/tag/v0.4.2).
- A forum developer key with `catalogue:read` and `releases:publish`, created on your forum Security page after staff grant publishing. Staff must also open at least one board to API publishing.
- A Usenet provider account with TLS posting. An NZBIndex API key enables automatic index checks; without one, confirm releases with an NZB from an index search such as Binsearch.

## Use

```sh
python3 uploader.py setup
python3 uploader.py prepare --title "Synthetic Book" --file book.m4b
python3 uploader.py start JOB_ID
python3 uploader.py resume JOB_ID --wait
python3 uploader.py status JOB_ID
python3 uploader.py list
```

Pass `--file` once per track for an MP3 book. `prepare` reads the audio and its tags, looks the book up through the forum, and checks the exact forum post with a dry run. It stops when an edition is ambiguous, file tags conflict with the lookup, or a likely duplicate exists. Choose with `--choose N` (or `--choose -1` for none), enter fields such as `--author`, add a reply to an existing release with `--discussion ID`, or confirm with `--accept-duplicate`.

`start` builds encrypted 7z volumes (32 MiB, encrypted headers) with 10 percent PAR2 recovery, posts them with Nyuu, and publishes. `resume` continues from the last saved step. `resume --wait` keeps checking the index, backing off from minutes to hourly. `resume --recheck` checks now.

### When to publish

Setup's `publish_after` decides when the forum post goes up:

- `upload` (the default) publishes as soon as the upload is confirmed: Nyuu exited cleanly and its own NZB covers every article. The post carries the line "Freshly uploaded: indexers can take up to 2 hours to list new posts." The index check carries on after publishing, in the background, until an index lists the release or 14 days pass. If no index lists it within 6 hours, the job asks for attention: search Binsearch and import its NZB with `check-nzb JOB_ID file.nzb --from-index`, or upload the book again as a reply to the thread. The app can't edit a post.
- `index` waits until an independent index lists the complete release, then publishes, so a post never points at nothing. It is slower: indexing can take hours.

Publishing on upload trusts your own provider's acceptance, which can't catch a provider that accepted the articles and never propagated them. The background check and its alert cover that. Each job keeps the mode it was created with.

Once a job is published and an index has confirmed it, its release volumes are deleted. The manifest and the NZBs stay. A job whose index checks ran out keeps its volumes.

### Several books

```sh
python3 uploader.py prepare-folder ~/Uploads/series
python3 uploader.py run-queue --wait
```

`prepare-folder` prepares one job per subfolder, each holding one book's audio, titled by the folder name. A book that needs a decision (an ambiguous edition, conflicting tags or a likely duplicate) is skipped with the reason; prepare it on its own with `prepare`. `run-queue` builds, uploads and publishes every queued job in turn, then runs index checks that have come due; `--wait` keeps running them until none is left. A job that fails keeps its state with the problem as its status and the queue moves on. `discard JOB_ID` removes a queued job that has not started uploading.

The desktop app does the same: "Add a folder of books…" reviews each book in turn, "Add to queue" keeps it for later, and "Upload and publish" starts everything queued. The Jobs screen lists every job with its own actions.

## When a job needs you

| State | What to do |
| --- | --- |
| `waiting_index` | Wait, or search the group on an independent index such as Binsearch for the release identifier, download its NZB and run `check-nzb JOB_ID file.nzb --from-index`. |
| `published`, flagged `!` in `list` | Published on upload, and no index has listed it in 6 hours. Search an index and run `check-nzb … --from-index`, or upload the book again as a reply to the thread. |
| `upload_uncertain` | Nyuu stopped before confirming every article. Check an index first with `check-nzb`. `retry-upload JOB_ID` posts again under a new identifier. |
| `publishing` | The forum did not answer. `resume` sends the same request with the same idempotency key, so it can never post twice. After replacing an expired key in `setup`, keep using the same forum account. |
| `error` after a rejected post | `retarget JOB_ID --board SLUG` or `--discussion ID` reuses the Usenet release with a new forum request. |
| `pending_approval` | The post exists and waits for a moderator. |

An NZB produced by your own upload proves the files were accepted. It does not show readers can find them: with `publish_after=index` it never publishes a job on its own, and it never ends the index check after publishing.

## Storage and privacy

Jobs live in `~/.local/share/abook-uploader` on Linux and `%LOCALAPPDATA%\abook-uploader` on Windows (`ABOOK_UPLOADER_HOME` overrides). The directory is private to your account. Keys, passwords, the archive password and the search identifier stay in the credential store. The job database refers to protected values by vault reference. Nyuu reads Usenet credentials from a private settings file that is removed when the upload ends. Never share the job directory, NZBs or logs.

Stopping an upload ends the local Nyuu process. Articles the server already accepted stay posted.

## Tests

```sh
python3 -m unittest discover -s tools/release-uploader -p 'test_*.py'
ABOOK_NYUU=/path/to/nyuu python3 -m unittest discover -s tools/release-uploader -p 'test_*.py'
```

The second form also posts generated files with the real Nyuu binary to a loopback NNTP server and checks the deterministic Message-ID mapping.
