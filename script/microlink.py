# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "requests",
#     "python-frontmatter",
#     "pyyaml",
# ]
# ///

import re
import requests
import logging
from pathlib import Path
import frontmatter
import time
import yaml

_MAPBOX_TOKEN_RE = re.compile(r'[?&]access_token=pk\.eyJ[A-Za-z0-9_.=\-]+')

for key in logging.Logger.manager.loggerDict:
    logging.getLogger(key).setLevel(logging.CRITICAL)


class Microlink(object):
    MICROLINK_API = "https://api.microlink.io"
    HAS_REACHED_LIMIT = False

    microlink_counter = 0

    @staticmethod
    def microlink(url):
        try:
            r = requests.get(url=Microlink.MICROLINK_API, params={'url': url})
            Microlink.microlink_counter += 1

            r_json = r.json()
            if 'status' in r_json and r_json['status'] == 'success':
                data = r_json['data']

                result = {}

                title = data['title']
                desc = data['description']
                image = data['image']['url'] if data.get(
                    'image') and type(data.get('image')) is dict else None
                logo = data['logo']['url'] if data.get(
                    'logo') and type(data.get('logo')) is dict else None

                if image:
                    result['image'] = _MAPBOX_TOKEN_RE.sub('', image)
                if desc:
                    result['desc'] = desc
                if title:
                    result['title'] = title
                if logo:
                    result['logo'] = _MAPBOX_TOKEN_RE.sub('', logo)
                return result
            elif r_json['status'] == 'fail':
                message = r_json['message']
                logging.error('Microlink error: {}'.format(message))
                if r.status_code == 429:
                    Microlink.HAS_REACHED_LIMIT = True
                return None

        except Exception as e:
            logging.error('Error processing {}'.format(url))
            logging.error(e)


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
        value = value[1:-1]
    return value


def insert_microlink(lines, link, data):
    """Insert a `microlink:` block after the rafaga item that owns `link`.

    Edits the raw lines only, so the rest of the file stays byte-identical
    (no key reordering, no rewrapping). Returns True when inserted.
    """
    link_re = re.compile(r'^(\s*(?:-\s+)?)link:\s*(.+?)\s*$')
    for i, line in enumerate(lines):
        m = link_re.match(line)
        if not m or _unquote(m.group(2)) != link:
            continue
        key_indent = len(m.group(1))
        end = i
        for j in range(i + 1, len(lines)):
            nxt = lines[j]
            if not nxt.strip():
                continue
            if len(nxt) - len(nxt.lstrip()) < key_indent:
                break
            end = j
        block = yaml.safe_dump({'microlink': data}, default_flow_style=False,
                               allow_unicode=True, sort_keys=True, width=10000)
        pad = ' ' * key_indent
        lines[end + 1:end + 1] = [pad + b for b in block.splitlines()]
        return True
    return False


def process(post, lines):
    """Fetch missing microlink data. Returns True if `lines` were changed."""
    changed = False
    for rafaga in post['rafagas']:
        if 'link' not in rafaga:
            rid = post['rid']
            logging.error(f'Error in rafaga {rid}, check the content!!')
        else:
            logging.debug(rafaga['link'])
            if rafaga.get('microlink') is not None or rafaga.get('invalid') or rafaga.get('nocheck'):
                logging.debug('Skipping link')
            elif Microlink.HAS_REACHED_LIMIT is not True:
                time.sleep(2)
                microlink_data = Microlink.microlink(rafaga['link'])
                if microlink_data is not None:
                    if insert_microlink(lines, rafaga['link'], microlink_data):
                        changed = True
                    else:
                        logging.warning('Could not place microlink for {}'.format(rafaga['link']))
    return changed


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format=' %(asctime)s - %(levelname)-8s %(message)s',
        datefmt='%I:%M:%S %p')

    p = Path('_posts/')
    for md in sorted(p.glob('**/*.md'), reverse=True)[:5]:
        if Microlink.HAS_REACHED_LIMIT:
            logging.warning('At Microlink limit, aborting')
            break
        if 'template' in str(md):
            continue
        text = md.read_text(encoding='utf-8')
        post = frontmatter.loads(text)
        if 'rid' in post and 'invalid' not in post:
            logging.info('Processing rafaga {}...'.format(post['rid']))
            lines = text.split('\n')
            if process(post, lines):
                md.write_text('\n'.join(lines), encoding='utf-8')

    logging.info('Made {} requests to microlink'.format(Microlink.microlink_counter))
