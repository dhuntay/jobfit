# Publish a JobFit feed atomically

JobFit can read `job-feed.json` while a producer is running. Have one writer publish the complete file in a single replacement.

1. Write the complete feed to a temporary file beside `job-feed.json`.
2. Parse and validate the JSON before publishing. For an upload, also confirm the temporary file matches the local file.
3. Replace `job-feed.json` with the temporary file using an operation that guarantees atomic replacement on that filesystem. If the operation fails, leave the existing feed in place.
4. For a remote upload, read back the published file and compare its SHA-256 checksum with the local copy.

## Over SFTP

Use a server and client that support atomic replacement of an existing destination, such as OpenSSH's [POSIX rename extension](https://github.com/openssh/openssh-portable/blob/master/PROTOCOL). Test with an existing, disposable destination first. If atomic replacement is unavailable, upload into a staging directory and let a trusted local process validate and publish using a same-filesystem atomic replacement. Deleting the destination before renaming the temporary file introduces a gap.

Use a dedicated key-only SFTP account confined to the imports folder and verify that shell access is denied. See the [private SFTP setup](muse-feed-setup.md#3-set-up-private-sftp-for-a-remote-producer) for server configuration and revocation.

## Feed format

- Save a UTF-8 JSON array without a byte-order mark.
- Use the fields shown in the [fictional feed](../examples/job-feed.json). Use bare URLs inside JSON strings. A listing link must match its declared source. The employer URL may be empty.
- Use an ISO 8601 timestamp with a UTC offset for the time the producer added the listing.
