# Reproducible builds

How to make sure that what you tested is what runs, on every computer, today and next year.

![Animation: two manifests ask a registry for the same image, one by tag and one by digest, and both get build A. Then somebody pushes build B under the same tag. The manifest with the tag now runs build B, and the one with the digest still runs build A. In this repo, make lint fails on an image without a digest.](digest.gif)

## The ideas

### One way in

"It works on my machine" often means that your machine ran different commands from the others. So give every task one command, and have everybody use it, the build server included.

**In this lab:** that is `make`. The checks on a pull request are one line, `make pr` ([`pr.yml`](../../../.github/workflows/pr.yml)). A [small tool](../../../tools/repo-checks/src/repo_checks/workflows.py) fails the build if a workflow ever does anything other than call `make`.

### Name things by their content

A version or a tag is a label, and labels can be moved. A **digest** is a fingerprint of the content: change one byte, and it is a different digest. If you ask by digest, you get exactly that content or an error.

**In this lab:**

| What | Pinned by |
| --- | --- |
| Container images | Digest |
| Command-line tools | Version and checksum ([`mise.lock`](../../../mise.lock)) |
| Go and Python packages | Version and checksum |
| Actions on GitHub | The full commit |

### The same input gives the same output

Most builds put something new in every time: the date, a folder's name, files in another order. Then you can't tell whether two builds differ because the code did.

**In this lab:** [ko](https://ko.build) builds the Go services without any of that. Unchanged code gives the same digest, so a second `make up` sees that there is nothing to do.

### Test against the real thing

A stand-in for the database passes tests that the real one would fail.

**In this lab:** the tests start real Postgres in a container, and read which image to use from the cluster's own settings. Upgrade one, and the other follows. Without Docker the tests fail rather than skip, because a skipped test looks like a pass ([`pgtest.go`](../../../app/internal/pgtest/pgtest.go)).

### Generated files must match their source

If a file is made from code, sooner or later somebody edits only one of the two.

**In this lab:** the dashboards are written in Python, and the JSON made from them is kept in the repo, so that a change can be reviewed. `make test` makes it again and fails if it differs.

### What it costs

Nothing updates by itself, security fixes included. Pinning only works if somebody moves the pins, so make that easy.

**In this lab:** next to most pins, a comment says how to find the next version.

## Try it

None of this needs the lab running, only `make tools`:

```sh
make test-workflows    # do the workflows only call make?
make lint-images       # does every image have a digest?
```

Now break it. In [`platform/gateway/traefik-values.yaml`](../../../platform/gateway/traefik-values.yaml), delete everything from the `@` to the end of the `tag:` line. Run `make lint-images` again, and read what it says. Then undo your change:

```sh
git checkout platform/gateway/traefik-values.yaml
```

## Check yourself

1. You deploy the same file twice, a month apart, and the second one breaks. What could have changed?
2. Why should a test fail, not skip, when Docker is missing?
3. What do you give up by pinning everything?

### Answers

1. Anything that the file names by a label: an image's tag, a package's version range, a tool's "latest".
2. A skipped test is easy to miss, and then nothing has checked the database code.
3. Automatic updates. You get them when you choose to, so you have to choose to.
