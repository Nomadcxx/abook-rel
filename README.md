# abook release uploader

I wrote this app to take the fiddly parts out of posting a release on [abook.link](https://abook.link). You give it a book's audio files. It packs them into encrypted 7-Zip volumes with par2 recovery files, uploads them to Usenet with Nyuu, and posts the release thread on the forum under your account, with the search string and password filled in. You can queue a whole series and leave it running.

The code lives at https://github.com/Nomadcxx/abook-rel. I use it on Linux. GitHub runs the full test suite on a Windows machine for every build, but I haven't posted a real book from Windows yet. If something breaks, tell me on IRC in #abook.link.

![The Jobs screen during an upload](docs/img/jobs-uploading.png)

## What you need

- **A forum account that can publish.** That means the Uploader group, which a moderator or admin adds to your account. Then make an API key: the [Making an API key](https://abook.link/d/112498) guide on the forum walks you through it (sign in first, or the link shows as not found).
- **A Usenet provider** that lets you post over TLS.
- **To run it from source:** Python 3.12 or newer, plus four free tools: FFprobe (part of FFmpeg), 7-Zip, par2 and [Nyuu 0.4.2](https://github.com/animetosho/Nyuu/releases/tag/v0.4.2). The download below has the tools in it and needs no Python.
- **A keyring** for your keys and passwords. Windows has Credential Manager built in. On Linux you need GNOME Keyring or KWallet running, which most desktops have. The app refuses to store secrets in a plain file.

## Install

### The download

1. Open [Releases](https://github.com/Nomadcxx/abook-rel/releases) and get the Windows zip or the Linux tar.gz.
2. Unpack it wherever you keep programs.
3. Run `abook-uploader.exe` on Windows, or `abook-uploader` on Linux.

FFprobe, 7-Zip, par2 and Nyuu sit in its `tools` folder, and the app uses them when the Tools fields in Setup are blank. I don't sign the Windows build, so Windows may stop it the first time: press **More info**, then **Run anyway**. To update, unpack the new version over the old folder. Your jobs and settings live elsewhere and stay put.

### From source on Windows

1. Install Python from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH** in the installer.
2. On the [GitHub page](https://github.com/Nomadcxx/abook-rel), press **Code → Download ZIP** and unzip it somewhere. If you use git: `git clone https://github.com/Nomadcxx/abook-rel.git`.
3. Open a terminal in that folder and run:
   ```
   py -m pip install -r requirements.txt
   ```
4. Install the tools:
   - FFmpeg: `winget install Gyan.FFmpeg`
   - 7-Zip: `winget install 7zip.7zip`
   - par2: download the Windows zip from [par2cmdline's releases](https://github.com/Parchive/par2cmdline/releases) and unzip `par2.exe`.
   - Nyuu: download `nyuu-v0.4.2-win32.7z` from [Nyuu 0.4.2](https://github.com/animetosho/Nyuu/releases/tag/v0.4.2) and unpack it with 7-Zip.
5. Start the app with `py desktop.py`.

If the app can't find a tool, put its full path in Setup under **Tools**. 7-Zip installs to `C:\Program Files\7-Zip\7z.exe`.

### From source on Linux

Install Python and the tools from your package manager.

- Ubuntu 24.04 or Debian 13: `sudo apt install python3-venv python3-tk ffmpeg 7zip par2`
- Arch: `sudo pacman -S python tk ffmpeg 7zip par2cmdline`

Nyuu isn't packaged. Download `nyuu-v0.4.2-linux-amd64.tar.xz` from [Nyuu 0.4.2](https://github.com/animetosho/Nyuu/releases/tag/v0.4.2), unpack it with `tar -xf`, and put `nyuu` somewhere on your PATH, such as `~/.local/bin`.

Then fetch the app and give it its own Python environment:

```sh
git clone https://github.com/Nomadcxx/abook-rel.git
cd abook-rel
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python desktop.py
```

After that, start it with `.venv/bin/python desktop.py` from that folder. To update later, run `git pull`.

## Using it

### Setup

The app opens on Setup the first time.

![Setup](docs/img/setup.png)

- **Forum.** The address is filled in. Paste your API key and press **Test and save**. Pick your default board, then press **Test and save** again.
- **Usenet server.** Your provider's server, TLS port (563 for most providers), username, password and posting connections (defaults to 12; Nyuu adds 1–4 check connections, so leave 4 below your provider's limit). Leave the newsgroup as `alt.binaries.mp3.abooks`. Versions before 0.2.0 used `alt.binaries.audiobooks`, and updating switches that over for you. Leave Poster blank for a random `From` header on each upload.
- **Tools.** Leave these blank to use the copies that come with the download, or the tools on your PATH if you run from source. Otherwise give the full path to each one.
- **Index.** The app checks NZBKing first, then NZBIndex, then Binsearch. NZBKing needs the username and password of a free NZBKing account, and NZBIndex needs an API key. Leave either blank to skip it. Binsearch needs neither.
- **Publish.** "As soon as the upload is confirmed" posts the thread once the upload is done. "After an index lists the release" waits until an index shows it, which can take hours.

Your keys and passwords go into the keyring. The app never writes them to a file or shows them again.

### Posting a book

1. On **New release**, type the book's title and press **Add files…**. Pick the M4B/M4A file(s) or every MP3 track of the book. Then press **Continue**.

   ![New release](docs/img/new-release.png)

2. **Review** reads the file tags and looks the book up. Pick the edition that matches (or "None of these"), fix anything wrong under **Book details**, and add a description. What you type stays if you pick a different edition. Under **Where to post**, pick the board for a new thread, or open and reply to an existing thread if the duplicate check finds a match. **Check post** shows the subject the forum will use, and **Check duplicates** re-checks the catalogue after edits.

   ![Review](docs/img/review.png)

3. Press **Upload and publish**. The **Jobs** screen follows each step: preparing the files, the upload, the forum post and the index check.

### Posting several books

Give each book its own folder, and put those folders inside one folder. On **New release**, press **Add a folder of books…** and pick the outer folder. The app shows each book's review in turn, titled by its folder name, so check the title. Press **Add to queue** for each book, or **Skip book**. On the last one, **Upload and publish all** starts the queue, and the app uploads and posts the books one after another. You can add a separate book partway through: review it, and the app goes back to the folder.

![Reviewing a folder of books](docs/img/folder-review.png)

### Posting to parking

Want to finish the thread before everyone sees it? Under **Where to post**, pick a Book Post Parking board. The list marks these "not public". You see them if your account can post there.

The upload runs as usual, and the job then says "Parked, not public yet". Press **Open forum post**, tidy up the thread, then use **Move** in the thread tools to put it on a release board. Abot announces it on IRC once you move it.

### After it's posted

The post tells readers "Freshly uploaded: indexers can take up to 2 hours to list new posts." The app checks Binsearch, plus NZBKing and NZBIndex if you set them up, in the background for up to 14 days. It asks NZBKing at most once every 30 minutes per release, to go easy on their server. **Check again** asks straight away. Once an index lists the release, the app deletes its packed copy. Your own audio files stay where they are.

![Published, waiting for an index](docs/img/jobs-published.png)

To check by hand at any time, press **Open on NZBKing** on the job. Sign in to NZBKing (the account is free), download the NZB, then press **Verify NZB…** in the app and answer **Yes**.

**Open on Binsearch** does the same search there, with no account: tick the release and create the NZB.

If no index lists the release within 6 hours, the job turns red. Check NZBKing and Binsearch as above. If neither has it, upload the book again as a reply to your thread. The app can't edit a post once it's up.

![A job that needs you](docs/img/jobs-attention.png)

### When a job needs you

| Status | What to do |
| --- | --- |
| Upload not confirmed | Nyuu stopped before the server confirmed every article. Press **Check again**, or **Verify NZB…** if you find it on an index. **Upload again…** posts a fresh copy under a new search string, so check first. |
| Waiting needs your attention | The index shows part of the release, or something odd. **Check again**, or **Verify NZB…**. |
| Published · not on an index yet | See "After it's posted" above. |
| Stopped with an error | The forum refused the board. **Change board…** posts the same upload somewhere else. |
| Publishing on the forum, key rejected | Your key expired or you revoked it. Make a new key on the same account, paste it into Setup and press **Publish now**. The app resends the same post and never posts twice. |
| Parked, not public yet | You posted to a Book Post Parking board. See "Posting to parking" above. |
| Published, waiting for moderator approval | Nothing to do. A moderator approves it. |

**Stop upload** ends the upload on your computer. Articles the server already took stay posted.

## Command line

`uploader.py` does everything the app does, for scripts or a headless box. Both share the same jobs.

```sh
python3 uploader.py setup                                  # same settings as the app's Setup
python3 uploader.py config [--connections 16]               # view or change non-secret settings
python3 uploader.py check-dupes --title "Book" --author "Author" # check the catalogue for duplicates
python3 uploader.py prepare --title "Book" --file book.m4b       # --file once per track; --board SLUG to override
python3 uploader.py start JOB_ID
python3 uploader.py resume JOB_ID [--wait] [--recheck]
python3 uploader.py status JOB_ID
python3 uploader.py list                                   # ! marks a job that needs you
python3 uploader.py prepare-folder ~/Uploads/series        # one job per subfolder
python3 uploader.py run-queue [--wait]                     # upload and post every queued job in turn
python3 uploader.py discard JOB_ID                         # drop a queued job before it uploads
python3 uploader.py check-nzb JOB_ID file.nzb --from-index # same as Verify NZB
python3 uploader.py retry-upload JOB_ID                    # same as Upload again
python3 uploader.py retarget JOB_ID --board SLUG           # same as Change board
```

`prepare` stops and tells you when it needs a decision: pick an edition with `--choose N` (`-1` for none), fill in fields such as `--author`, `--cover-url`, `--abridged`, `--tags`, `--proxy-for` or `--board SLUG`, reply to an existing thread with `--discussion ID`, or post anyway with `--accept-duplicate`. `prepare-folder` skips any book that needs a decision and tells you why, so you can prepare that one on its own. `resume --wait` and `run-queue --wait` keep running the index checks until none is left.

Select the matching Audible edition to add its product link. If you already know the edition's ASIN, enter it on Review or pass `--audible-asin`.

## Your files and privacy

Jobs live in `~/.local/share/abook-uploader` on Linux and `%LOCALAPPDATA%\abook-uploader` on Windows. Set `ABOOK_UPLOADER_HOME` to use another folder. Only your account can read it. The keyring holds your keys, passwords, and each release's archive password and search string. Nyuu reads your Usenet login from a private file that the app deletes when the upload ends.

Don't share the job folder, NZBs or logs. The file names in them contain the search string.

## How it works

Each job saves its progress before every step that touches Usenet or the forum. A crash, a closed window or a lost connection never leads to a second upload or a second post: the app picks up where it stopped and resends the same forum request under the same key.

Publishing as soon as the upload is done trusts your provider's word that it took every article. That can't catch a provider that accepted the articles and never passed them on, which is what the index check and its 6-hour warning are for. "After an index lists the release" avoids that gap, at the cost of a slower post.

## Tests

From this folder:

```sh
python3 -m unittest discover -p 'test_*.py'
ABOOK_NYUU=/path/to/nyuu python3 -m unittest discover -p 'test_*.py'
```

The second form also posts generated files with the real Nyuu binary to a test server on your own machine and checks the Message-IDs it produces. `python3 desktop.py --prototype` opens the app against simulated uploads and a simulated forum, so you can click through every screen without posting anything.

## License

GPL 3.0, see [LICENSE](LICENSE). The tools in the download keep their own licenses, listed in `licenses/THIRD-PARTY.txt`.
