# File : get_events.py
# Author: Amin GHELIS
# Date: 30/08/2023

import os
import sys
import enum
import json
import gzip
from time import time, sleep
from argparse import ArgumentParser

import requests
from dotenv import load_dotenv

USER_AGENT = "netskope-api-events-retriever"

# Seconds before an HTTP request is abandoned
REQUEST_TIMEOUT = 60

# Number of times a request is retried when the API asks to slow down (429) or fails (5xx)
MAX_RETRIES = 5

# Upper bound, in seconds, for a single wait requested by an API
MAX_WAIT = 120


class TimeRange(enum.Enum):
    """Time ranges accepted by the --timerange argument: (label, duration in seconds)"""
    TR_5M = ('5m', 300)
    TR_30M = ('30m', 1800)
    TR_60M = ('60m', 3600)
    TR_24H = ('24h', 86400)
    TR_7D = ('7d', 604800)
    TR_30D = ('30d', 2592000)


class NetskopeEventType(enum.Enum):
    """Event types served by /api/v2/events/dataexport/events/<type>"""
    APPLICATION = "application"
    AUDIT = "audit"
    CONNECTION = "connection"
    INCIDENT = "incident"
    INFRASTRUCTURE = "infrastructure"
    NETWORK = "network"
    PAGE = "page"


class ConfigError(Exception):
    """Raised when the .env configuration is missing or invalid"""


class NetskopeAPIError(Exception):
    """Raised when the Netskope API cannot be reached or returns an error"""


class CortexCollectorError(Exception):
    """Raised when the Cortex XDR HTTP collector cannot be reached or rejects the events"""


def _header_seconds(response: requests.Response, *names: str):
    """Return the first header among `names` that holds a number of seconds, or None"""
    for name in names:
        try:
            return float(response.headers[name])
        except (KeyError, ValueError):
            continue
    return None


class NetSkopeAPI:
    """Client for the Netskope REST API v2 dataexport iterator.

    The REST API v1 (/api/v1/events) has been retired by Netskope. Events are now read
    from /api/v2/events/dataexport/events/<type>, page by page:

    - `operation=<epoch timestamp>` starts the iterator at that timestamp
    - `operation=next` returns the following page (up to 10,000 events)

    The position is stored on the Netskope side under the `index` name, which must be
    unique to this consumer: two clients reading the same event type with the same
    index at the same time get a 409.
    """

    EVENTS_ENDPOINT = "/api/v2/events/dataexport/events"
    TOKEN_HEADER = "Netskope-Api-Token"

    def __init__(self, tenant_url: str, api_token: str, index: str, verify=True):
        self.tenant_url = tenant_url.rstrip("/")
        self.index = index
        self.session = requests.Session()
        self.session.verify = verify
        self.session.headers.update({
            self.TOKEN_HEADER: api_token,
            "User-Agent": USER_AGENT,
        })

    def _query(self, event_type: str, operation: str) -> dict:
        """Perform one iterator request and return the decoded response

        Args:
            event_type (str): Event type, ex: application

            operation (str): Epoch timestamp to start from, or "next"

        Returns:
            dict: response of the Netskope API, ex: { "ok": 1, "result": [...], "wait_time": 5 }
        """
        url = f"{self.tenant_url}{self.EVENTS_ENDPOINT}/{event_type}"
        params = {"operation": operation, "index": self.index}

        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.get(
                    url, params=params, timeout=REQUEST_TIMEOUT)
            except requests.exceptions.RequestException as error:
                raise NetskopeAPIError(
                    f"Cannot reach the Netskope API: {error}") from error

            if attempt > MAX_RETRIES:
                break

            # Rate limit reached (4 requests / second / endpoint): wait as instructed
            if response.status_code == 429:
                delay = _header_seconds(
                    response, "Retry-After", "RateLimit-Reset")
                sleep(min(delay if delay is not None else 1, MAX_WAIT))
                continue

            # Server error: Netskope asks to back off 5 seconds before retrying
            if response.status_code >= 500:
                sleep(5)
                continue

            break

        if response.status_code == 403:
            raise NetskopeAPIError(
                f"Netskope API returned 403 for \"{event_type}\" events: the token is expired or "
                f"does not have the Read privilege on {self.EVENTS_ENDPOINT}/{event_type}")

        if response.status_code == 409:
            raise NetskopeAPIError(
                f"Netskope API returned 409 for \"{event_type}\" events: another client is reading "
                f"this event type with the iterator index \"{self.index}\". Use a unique index "
                f"(NETSKOPE_ITERATOR_INDEX) and run a single instance at a time")

        if not response.ok:
            raise NetskopeAPIError(
                f"Error from the Netskope API: {response.status_code} - {response.text}")

        try:
            data = response.json()
        except ValueError as error:
            raise NetskopeAPIError(
                "Cannot decode the response from the Netskope API") from error

        if not isinstance(data, dict) or "result" not in data or not data.get("ok", 1):
            raise NetskopeAPIError(
                f"Unexpected response from the Netskope API: {response.text[:500]}")

        return data

    def iter_event_pages(self, event_type: NetskopeEventType, start_time: int, end_time: int):
        """Yield the events of the given type between two timestamps, one page at a time

        The iterator has no end bound: reading stops on the first empty page (nothing
        more to read) or on the first page holding events newer than `end_time`.

        Args:
            event_type (NetskopeEventType): Type of the events to retrieve

            start_time (int): Epoch timestamp (seconds) to start from

            end_time (int): Epoch timestamp (seconds) after which events are ignored

        Yields:
            list: events of one page
        """
        operation = str(start_time)

        while True:
            data = self._query(event_type.value, operation)
            operation = "next"

            events = data.get("result") or []
            if not events:
                return

            in_range = [event for event in events
                        if not _is_after(event, end_time)]
            if in_range:
                yield in_range

            # Events newer than the requested range reached: nothing more to read
            if len(in_range) < len(events):
                return

            # Netskope tells how long to wait before requesting the next page
            wait_time = data.get("wait_time")
            if isinstance(wait_time, (int, float)) and wait_time > 0:
                sleep(min(wait_time, MAX_WAIT))


def _is_after(event: dict, end_time: int) -> bool:
    """Tell whether the event timestamp is later than `end_time` (False when unknown)"""
    timestamp = event.get("timestamp") if isinstance(event, dict) else None
    return isinstance(timestamp, (int, float)) and timestamp > end_time


class CortexHTTPCollector:
    """Client for a Cortex XDR HTTP log collector configured with the JSON log format"""

    ENDPOINT = "/logs/v1/event"

    # A request body can hold up to 10 MB, 1 MiB is the size recommended by Palo Alto
    MAX_BATCH_BYTES = 1024 * 1024

    # A single record cannot exceed 5 MB
    MAX_RECORD_BYTES = 5 * 1024 * 1024

    def __init__(self, collector_url: str, authorization_token: str, compression: str = "gzip", verify=True) -> None:
        # Accept both the tenant API URL and the full collector URL copied from the console
        collector_url = collector_url.rstrip("/")
        if not collector_url.endswith(self.ENDPOINT):
            collector_url += self.ENDPOINT

        self.collector_url = collector_url
        self.compression = compression
        self.session = requests.Session()
        self.session.verify = verify
        self.session.headers.update({
            # The key is sent as is, without any prefix
            "Authorization": authorization_token,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        })

    def _batches(self, data: list):
        """Yield newline-delimited JSON bodies no larger than MAX_BATCH_BYTES (before compression)"""
        lines, size = [], 0

        for entry in data:
            try:
                line = json.dumps(entry).encode("utf-8")
            except (TypeError, ValueError):
                print(
                    f"Not able to serialize entry {str(entry)[:200]}, proceeding..", file=sys.stderr)
                continue

            if len(line) > self.MAX_RECORD_BYTES:
                print(
                    f"Event larger than {self.MAX_RECORD_BYTES} bytes skipped, the collector would reject it",
                    file=sys.stderr)
                continue

            if lines and size + len(line) + 1 > self.MAX_BATCH_BYTES:
                yield b"\n".join(lines)
                lines, size = [], 0

            lines.append(line)
            size += len(line) + 1

        if lines:
            yield b"\n".join(lines)

    def _post(self, body: bytes) -> None:
        """Send one body to the collector, retrying when the rate limit is reached"""
        headers = {}
        if self.compression == "gzip":
            headers["Content-Encoding"] = "gzip"
            body = gzip.compress(body)

        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.post(
                    self.collector_url, headers=headers, data=body, timeout=REQUEST_TIMEOUT)
            except requests.exceptions.RequestException as error:
                raise CortexCollectorError(
                    f"Cannot reach the Cortex XDR HTTP collector: {error}") from error

            # Rate limit reached (400 requests / second / endpoint)
            if response.status_code == 429 and attempt <= MAX_RETRIES:
                delay = _header_seconds(response, "Retry-After")
                sleep(min(delay if delay is not None else attempt, MAX_WAIT))
                continue

            break

        hints = {
            401: "the authorization token is incorrect or the HTTP collector is deleted / disabled",
            404: "the collector URL is wrong",
            413: "the request is larger than the 10 MB limit",
            429: "the rate limit is still exceeded after several retries",
            500: "the collector is not configured with the JSON log format, or its compression "
                 "setting does not match CORTEX_XDR_COMPRESSION",
        }

        if not response.ok:
            hint = hints.get(response.status_code)
            raise CortexCollectorError(
                f"Error while sending events to the HTTP Collector: {response.status_code} - "
                f"{response.text}" + (f" ({hint})" if hint else ""))

        # A successful request is answered with { "error": "false" }
        try:
            error = response.json().get("error", "false")
        except (ValueError, AttributeError):
            return

        if str(error).lower() != "false":
            raise CortexCollectorError(
                f"The HTTP Collector reported an error: {response.text}")

    def send_json_data(self, data: list) -> int:
        """Send the provided JSON serializable entries to the HTTP Collector

        Entries are sent as newline-delimited JSON, in as many requests as needed to
        stay under the recommended request size.

        Args:
            data (list): List of python dictionnaries, the data to send

        Returns:
            int: number of requests sent
        """
        requests_sent = 0
        for body in self._batches(data):
            self._post(body)
            requests_sent += 1

        return requests_sent


def load_config() -> dict:
    """Load the configuration from the environment / the .env file

    Returns:
        dict: configuration values
    """
    load_dotenv()

    tenant_url = os.getenv("NETSKOPE_TENANT_URI")
    api_key = os.getenv("NETSKOPE_API_KEY")
    if not tenant_url or not api_key:
        raise ConfigError(
            "NETSKOPE_TENANT_URI and NETSKOPE_API_KEY are required")

    # Optional: an empty value means "use the default certificate store"
    cafile = os.getenv("CAFILE") or None
    if cafile is None:
        print("Info: No CA file were loaded. If you are reaching the NetSkope API behind a proxy that performs SSL traffic inspection, please make sure to provide a CA File in the .env file")
    elif not os.path.isfile(cafile):
        raise ConfigError(f"CAFILE does not exist: {cafile}")

    # Cortex XDR HTTP Collector config, only needed to forward events
    cortex_url = os.getenv("CORTEX_XDR_TENANT_API_URL") or None
    cortex_token = os.getenv("CORTEX_XDR_TENANT_API_TOKEN") or None
    if cortex_url is not None and cortex_token is None:
        raise ConfigError(
            "Cortex XDR HTTP Collector URL provided but no API Token provided, please make sure to provide a Cortex XDR HTTP Collector Token in the .env file")

    cortex_compression = (
        os.getenv("CORTEX_XDR_COMPRESSION") or "gzip").lower()
    if cortex_compression not in COMPRESSION_CHOICES:
        raise ConfigError(
            f"CORTEX_XDR_COMPRESSION must be one of: {', '.join(COMPRESSION_CHOICES)}")

    return {
        "tenant_url": tenant_url,
        "api_key": api_key,
        "index": os.getenv("NETSKOPE_ITERATOR_INDEX") or DEFAULT_ITERATOR_INDEX,
        "verify": cafile if cafile is not None else True,
        "cortex_url": cortex_url,
        "cortex_token": cortex_token,
        "cortex_compression": cortex_compression,
    }


# Extracting the time ranges string id for the arguments choices
TIMERANGE_CHOICES = [timerange.value[0] for timerange in TimeRange]
EVENT_TYPE_CHOICES = [event_type.value for event_type in NetskopeEventType]
COMPRESSION_CHOICES = ["gzip", "uncompressed"]

# Default argument values
DEFAULT_TIMERANGE = TimeRange.TR_60M.value[0]
DEFAULT_OUTPUT_DIR = 'events'
DEFAULT_EVENT_TYPES = ['application', 'page',
                       'audit', 'infrastructure', 'network']
DEFAULT_ITERATOR_INDEX = 'netskope-api-events-retriever'


def create_dir_if_not_exists(path: str):
    """Creates a directory if non-existent. If the provided path contains multiple level of directories, it will create them all.

    Args:
        path (str): Path of the directory
    """
    try:
        os.makedirs(path, exist_ok=True)
    except FileExistsError:
        print("Cannot create events output directory, a file with the same name already exists", file=sys.stderr)
        sys.exit(1)

    # If path already exists, checking that we have write permission
    if not os.access(path, os.W_OK):
        print(
            f'Cannot write in directory : {path}, permission denied', file=sys.stderr)
        sys.exit(1)


def write_events_to_json_file(dir_path: str, event_type: str, events: list):
    """Writes the provided events to a ``.json`` file

    Args:
        dir_path (str): Directory path where to save the events file
        event_type (str): Events type, used to append them to the file name
        events (list): Events to save into file
    """
    if len(events) == 0:
        return

    # Retrieving the earliest and the latest event timestamps, whatever the order of the events
    timestamps = [event.get('timestamp') for event in events
                  if isinstance(event.get('timestamp'), (int, float))]
    earliest_event = min(timestamps) if timestamps else None
    lastest_event = max(timestamps) if timestamps else None

    file_name = f"events_{event_type}_{str(earliest_event)}-{str(lastest_event)}.json"

    with open(os.path.join(dir_path, file_name), 'w') as outfile:
        json.dump(events, outfile)


def main():
    parser = ArgumentParser(
        description="Simple script to retrieve events from the Netskope Platform")

    parser.add_argument('-t', '--timerange', type=str,
                        help=f"time range of the events, default : {DEFAULT_TIMERANGE}",  choices=TIMERANGE_CHOICES, default=DEFAULT_TIMERANGE)

    parser.add_argument('-et', '--event-types', type=str, nargs='+',
                        help=f"event types to retrieve, default : {' '.join(DEFAULT_EVENT_TYPES)}", choices=EVENT_TYPE_CHOICES, default=DEFAULT_EVENT_TYPES)

    parser.add_argument('-od', '--output-dir', type=str,
                        help=f"output dir, default is {DEFAULT_OUTPUT_DIR}", default=DEFAULT_OUTPUT_DIR)

    parser.add_argument('-fw', '--forward', action='store_true',
                        help="Forward events directly to the configured HTTP collector instead of saving them to .json files")

    parsed_args = parser.parse_args()

    try:
        config = load_config()
    except ConfigError as error:
        print(
            f"Cannot load environment variables, please check that you have a valid \".env\" file (example in \".env.example\" file)\n{error}", file=sys.stderr)
        sys.exit(1)

    # No need to check for the API token, check is already done while loading the configuration
    if parsed_args.forward and config["cortex_url"] is None:
        print("Error: forward argument set to send events to the Cortex HTTP Collector but no URL provided, please check your .env file", file=sys.stderr)
        sys.exit(1)

    # time_range cannot be None at this point because of imposed choices in the parser
    time_range = next(
        timerange for timerange in TimeRange if timerange.value[0] == parsed_args.timerange)
    end_time = int(time())
    start_time = end_time - time_range.value[1]

    # Removing duplicates while keeping the order given on the command line
    event_types = [NetskopeEventType(event_type)
                   for event_type in dict.fromkeys(parsed_args.event_types)]

    output_dir = parsed_args.output_dir

    # Initializing API Instance
    netskope_api = NetSkopeAPI(
        config["tenant_url"], config["api_key"], config["index"], verify=config["verify"])

    try:
        if parsed_args.forward:
            cortex_http_collector = CortexHTTPCollector(
                collector_url=config["cortex_url"], authorization_token=config["cortex_token"],
                compression=config["cortex_compression"], verify=config["verify"])

            # Forwarding the events page by page, so that memory usage stays bounded
            for event_type in event_types:
                count = 0
                for events in netskope_api.iter_event_pages(event_type, start_time, end_time):
                    cortex_http_collector.send_json_data(events)
                    count += len(events)
                print(f"{count} {event_type.value} events sent")

            print("Events sent to the Cortex HTTP Collector")

        else:
            # Preparing the events destination folder
            create_dir_if_not_exists(output_dir)

            # Writing one json file per event type
            for event_type in event_types:
                events = [event for page in netskope_api.iter_event_pages(
                    event_type, start_time, end_time) for event in page]
                write_events_to_json_file(
                    output_dir, event_type.value, events)
                print(f"{len(events)} {event_type.value} events retrieved")

            print(f"Events written to directory {output_dir}")

    except (NetskopeAPIError, CortexCollectorError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
