# NetSkope API events retriever

This script allows you to retrieve events from the NetSkope Platform API

## How to use

Clone the repo :

```bash
git clone git@gitlab.com:rustaman/netskope-api-events-retriever.git
# or
git clone https://gitlab.com/rustaman/netskope-api-events-retriever.git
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
TENANT_URI='https://<tenant-name>.goskope.com'
NETSKOPE_API_KEY='<api-key>'
CAFILE=''
```

Launch the program with `--help` argument to see usage:

```bash
python get_events.py --help
```
