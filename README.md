# NetSkope API events retriever

This script allows you to retrieve events from the NetSkope Platform API.

The retrieved events can be :

- Saved to .json files (default behavior)
- Send to a Cortex HTTP event collector (using `-fw` argument)

## Supported APIs

| API | Endpoint | Reference |
| --- | --- | --- |
| Netskope REST API v2 (dataexport iterator) | `GET /api/v2/events/dataexport/events/<type>` | [Using the REST API v2 dataexport iterator endpoints](https://docs.netskope.com/en/using-the-rest-api-v2-dataexport-iterator-endpoints) |
| Cortex XDR HTTP log collector | `POST /logs/v1/event` | [Set up an HTTP log collector to receive logs](https://cortex-docs.paloaltonetworks.com/cortex-xdr/configure-cortex-xdr/cortex-xdr-data-sources/vendor-specific-data-sources/http-log-collector/set-up-an-http-log-collector-to-receive-logs) |

The Netskope REST API v1 (`/api/v1/events`), used by the previous versions of this script, has been
[retired by Netskope](https://docs.netskope.com/en/netskope-product-eol-announcements) and is no longer supported.

## Requirements

### Netskope

A **REST API v2 token** with the `Read` privilege on each endpoint you want to retrieve:
`/api/v2/events/dataexport/events/application`, `/page`, `/audit`, `/infrastructure`, `/network`
(and `/connection`, `/incident` if you request them with `-et`).
See [REST API v2 overview](https://docs.netskope.com/en/rest-api-v2-overview-312207/) to create the token.
A REST API v1 token does not work.

The script reads events through a Netskope iterator, identified by an index name
(`NETSKOPE_ITERATOR_INDEX`). Keep this name unique to this script and do not run two instances
at the same time with the same index: Netskope answers `409` to concurrent readers.

### Cortex XDR (only with `-fw`)

An HTTP log collector configured with:

- **Log Format**: `JSON`
- **Compression**: `gzip` (default of this script) or `uncompressed`, set the same value in `CORTEX_XDR_COMPRESSION`

## How to use

Clone the repo :

```bash
git clone git@github.com:amghelis/netskope-api-events-retriever.git
# or
git clone https://github.com/amghelis/netskope-api-events-retriever.git
```

Install the required modules:

```bash
pip install -r requirements.txt

# On windows, truststore may be required if behind an ssl inspection proxy
pip install -r requirements.txt --use-feature=truststore
```

Copy the `.env.example` file :

```bash
cp .env.example .env
```

Complete the `.env` file, replace the template values with yours:

```bash
NETSKOPE_TENANT_URI='https://<tenant-name>.goskope.com'
NETSKOPE_API_KEY='<api-v2-token>'
# Optional: name of the iterator index, must be unique to this consumer
NETSKOPE_ITERATOR_INDEX='netskope-api-events-retriever'
# Optional variables, only if you need the associated feature
CORTEX_XDR_TENANT_API_URL='https://api-<tenant-external-url>'
CORTEX_XDR_TENANT_API_TOKEN='<api-key>'
CORTEX_XDR_COMPRESSION='gzip'
CAFILE=''
```

`CAFILE` is the path of a CA bundle, used for both Netskope and Cortex XDR requests. Leave it empty
to use the default certificate store.

Launch the program with `--help` argument to see usage:

```bash
python get_events.py --help
```

Examples:

```bash
# Last 60 minutes of application, page, audit, infrastructure and network events, saved to ./events
python get_events.py

# Last 24 hours of audit and incident events
python get_events.py -t 24h -et audit incident

# Last 30 minutes, forwarded to the Cortex XDR HTTP collector
python get_events.py -t 30m -fw
```

## Behavior

- Events are requested from `now - timerange`, 10,000 events per page, until Netskope has nothing
  more to return. The script waits between pages as instructed by the API (`wait_time`) and retries
  on `429` and `5xx` responses.
- With `-fw`, events are sent to Cortex XDR as newline-delimited JSON, in requests of at most 1 MiB
  before compression (the size recommended by Palo Alto Networks). Events larger than 5 MB are skipped.
