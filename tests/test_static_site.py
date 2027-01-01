"""Run the VM programs with BusyBox sh: the publisher with real Git repositories, the operations with a fake cloudflared."""
import base64
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

VM = Path(__file__).resolve().parents[1] / 'vm'
URL = 'https://git.example/family/site'
PAGE = '<!doctype html><html>%s</html>\n'
LONG = '/'.join('d' * 120 for _ in range(3))
SHELL = [str(Path(shutil.which('busybox')).resolve()), 'sh']


def busybox_tools(directory):
    """The VM has only the BusyBox tools."""
    directory.mkdir()
    program = str(Path(shutil.which('busybox')).resolve())
    for name in subprocess.run([program, '--list'], check=True, capture_output=True, text=True).stdout.split():
        (directory / name).symlink_to(program)


class PublisherCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='static-site-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo, self.site = self.root / 'repo', self.root / 'site'
        self.site.mkdir()
        self.git('init', '--quiet', '-b', 'main', str(self.repo))
        # The publisher permits only HTTPS. This git on the PATH serves the URL from the local repository.
        tools = self.root / 'bin'
        busybox_tools(tools)
        real = shutil.which('git')
        (tools / 'git').write_text('#!/bin/sh\necho "$*" >>%s\nexport GIT_ALLOW_PROTOCOL=file GIT_CONFIG_COUNT=1 '
                                   'GIT_CONFIG_KEY_0=url.file://%s.insteadOf GIT_CONFIG_VALUE_0=%s\nexec %s "$@"\n'
                                   % (self.root / 'calls', self.repo, URL, real))
        (tools / 'git').chmod(0o755)
        self.path = str(tools)

    def git(self, *args):
        environment = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid', GIT_COMMITTER_NAME='t',
                           GIT_COMMITTER_EMAIL='t@example.invalid', GIT_CONFIG_GLOBAL='/dev/null')
        return subprocess.run(['git', *args], env=environment, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files, links=()):
        for path in self.repo.iterdir():
            if path.name != '.git':
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        for name, target in links:
            (self.repo / name).symlink_to(target)
        self.git('-C', str(self.repo), 'add', '-A')
        self.git('-C', str(self.repo), 'commit', '--quiet', '--allow-empty', '-m', 'site')
        return self.git('-C', str(self.repo), 'rev-parse', 'HEAD')

    def publish(self, mode='once', **environment):
        values = dict({'PATH': self.path, 'SITE_DIR': str(self.site), 'STATUS_FILE': str(self.root / 'status'),
                       'REPOSITORY': URL, 'BRANCH': 'main', 'SOURCE_DIR': 'www'}, **environment)
        result = subprocess.run([*SHELL, str(VM / 'publisher'), mode], env=values, capture_output=True, text=True)
        if mode == 'check':
            return result.returncode, result.stderr.strip()
        return result.returncode, (self.root / 'status').read_text().split(' ', 1)[1].strip()

    def live(self):
        root = self.site / 'current'
        return {str(path.relative_to(root)): path.read_text() for path in root.rglob('*') if path.is_file()}


class PublisherTest(PublisherCase):
    def test_a_commit_replaces_the_whole_site(self):
        commit = self.commit({'www/index.html': PAGE % 'one', 'www/old.html': PAGE % 'old', 'README.md': 'not published'})
        self.assertEqual(self.publish(), (0, 'published: commit %s of %s' % (commit, URL)))
        self.assertEqual(self.live(), {'index.html': PAGE % 'one', 'old.html': PAGE % 'old'})
        commit = self.commit({'www/index.html': PAGE % 'two', 'www/pollen/index.html': PAGE % 'pollen',
                              'www/assets/main.css': 'body{}', 'www/.well-known/security.txt': 'Contact: x',
                              'www/' + LONG: 'a path that a simple tar header cannot hold'})
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(set(self.live()), {'index.html', 'pollen/index.html', 'assets/main.css',
                                            '.well-known/security.txt', LONG})
        self.assertEqual((self.site / 'commit').read_text().strip(), commit)
        # Only the live tree stays, readable for the account of the web server.
        self.assertEqual(sorted(path.name for path in self.site.iterdir()), ['commit', 'current', 'source', 'trees'])
        trees = list((self.site / 'trees').iterdir())
        self.assertEqual(len(trees), 1)
        self.assertEqual({path.stat().st_mode & 0o777 for path in [trees[0], *trees[0].rglob('*')]}, {0o755, 0o644})

    def test_a_refused_commit_keeps_the_last_good_site(self):
        self.commit({'www/index.html': PAGE % 'good'})
        self.assertEqual(self.publish()[0], 0)
        good = {'www/index.html': PAGE % 'new'}
        cases = {'refused path: .secret': (dict(good, **{'www/.secret': 'x'}), ()),
                 'refused path: a/.git-x': (dict(good, **{'www/a/.git-x': 'x'}), ()),
                 'refused path: a b.txt': (dict(good, **{'www/a b.txt': 'x'}), ()),
                 'refused path: "': (dict(good, **{'www/\u00e9.txt': 'x'}), ()),
                 'not a regular file (mode 120000): link': (good, [('www/link', '/etc/passwd')]),
                 'empty file: empty.txt': (dict(good, **{'www/empty.txt': ''}), ()),
                 'larger than 16777216 bytes: big.bin': (dict(good, **{'www/big.bin': bytes(16777217)}), ()),
                 'not an HTML page: sub/page.HTML': (dict(good, **{'www/sub/page.HTML': 'text'}), ()),
                 'no directory www in the commit': ({'other/index.html': PAGE % 'x'}, ())}
        for message, (files, links) in cases.items():
            with self.subTest(message=message):
                commit = self.commit(files, links)
                code, status = self.publish()
                self.assertEqual(code, 2, status)
                self.assertTrue(status.startswith('refused: commit ' + commit), status)
                self.assertIn(message, status)
                self.assertEqual(self.live(), {'index.html': PAGE % 'good'})
                self.assertEqual(len(list((self.site / 'trees').iterdir())), 1)

    def test_a_site_above_the_total_size_is_refused_before_it_is_unpacked(self):
        self.commit(dict({'www/index.html': PAGE % 'x'}, **{'www/f%d.bin' % n: bytes([n]) * 2097152 for n in range(81)}))
        code, status = self.publish()
        self.assertEqual(code, 2)
        self.assertIn('the site is larger than 167772160 bytes', status)
        self.assertNotIn(' archive ', (self.root / 'calls').read_text())

    def test_an_unreadable_repository_keeps_the_site_and_names_the_cause(self):
        self.commit({'www/index.html': PAGE % 'good'})
        self.assertEqual(self.publish()[0], 0)
        code, status = self.publish(BRANCH='absent')
        self.assertEqual((code, status), (1, 'failed: cannot read the branch absent of %s: the branch does not exist' % URL))
        self.repo.rename(self.root / 'gone')
        code, status = self.publish()
        self.assertEqual(code, 1)
        self.assertIn('fatal:', status)
        self.assertEqual(self.live(), {'index.html': PAGE % 'good'})

    def test_a_repeated_publication_says_that_the_commit_was_in_service(self):
        self.commit({'www/index.html': PAGE % 'one'})
        self.publish()
        code, status = self.publish()
        self.assertEqual(code, 0)
        self.assertTrue(status.endswith('(it was in service already)'), status)

    def start(self, **environment):
        """The publisher as the service runs it, with its queue."""
        queue, answer = self.root / 'queue', self.root / 'answer'
        if not queue.exists():
            os.mkfifo(queue)
        (self.root / 'status').unlink(missing_ok=True)
        values = dict({'PATH': self.path, 'SITE_DIR': str(self.site), 'STATUS_FILE': str(self.root / 'status'), 'QUEUE': str(queue),
                       'ANSWER': str(answer), 'REPOSITORY': URL, 'BRANCH': 'main', 'SOURCE_DIR': 'www'}, **environment)
        process = subprocess.Popen([*SHELL, str(VM / 'publisher')], env=values)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.wait(lambda: (self.root / 'status').exists())
        return process

    def wait(self, condition):
        end = time.monotonic() + 20
        while not condition():
            self.assertLess(time.monotonic(), end, 'the publisher did not answer')
            time.sleep(0.05)

    def test_the_publisher_asks_the_git_host_only_for_a_request_or_a_new_source(self):
        calls, answer = self.root / 'calls', self.root / 'answer'
        first = self.commit({'www/index.html': PAGE % 'one', 'other/index.html': PAGE % 'other'})
        process = self.start()
        self.assertIn('published: commit ' + first, (self.root / 'status').read_text())
        second = self.commit({'www/index.html': PAGE % 'two', 'other/index.html': PAGE % 'other'})
        calls.unlink()
        time.sleep(1.5)
        self.assertFalse(calls.exists() and calls.read_text())
        self.assertEqual(self.live(), {'index.html': PAGE % 'one'})
        # Two requests in the queue get two answers, in their order.
        with (self.root / 'queue').open('w') as queue:
            queue.write('r1\nr2\n')
        self.wait(lambda: answer.exists() and answer.read_text() == 'r2\n0\n')
        self.assertEqual((self.site / 'commit').read_text().strip(), second)
        self.assertEqual(self.live(), {'index.html': PAGE % 'two'})
        self.assertIsNone(process.poll())
        process.kill()
        # A restart with the same source, for example after a power cut, serves the last site without the Git host.
        calls.unlink()
        self.start().kill()
        self.assertIn('started: the site of the last publication is in service', (self.root / 'status').read_text())
        self.assertNotIn('ls-remote', calls.read_text())
        self.start(SOURCE_DIR='other')
        self.assertEqual(self.live(), {'index.html': PAGE % 'other'})

    def test_only_an_https_url_without_a_user_and_safe_names_are_accepted(self):
        for name, values in {'repository': ('', 'http://git.example/a/b', 'https://user@git.example/a', 'file:///etc',
                                            'git@git.example:a/b', 'https://git.example/', '--upload-pack=x'),
                             'branch': ('', '-x', 'a..b', 'a/', 'x.lock'), 'source-dir': ('', '/etc', '../www', 'a//b', '.git', 'a/')}.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    code, status = self.publish(**{name.upper().replace('-', '_'): value})
                    self.assertEqual(code, 1)
                    self.assertTrue(status.startswith('failed: the parameter ' + name), status)
                    # The service start shows the same reason on the console.
                    self.assertEqual(self.publish('check', **{name.upper().replace('-', '_'): value}),
                                     (1, status.removeprefix('failed: ')))
        self.assertEqual(self.publish('check'), (0, ''))
        self.assertNotIn('ls-remote', (self.root / 'calls').read_text() if (self.root / 'calls').exists() else '')

    def test_git_itself_permits_only_https(self):
        # Without the git of this test on the PATH, the same program refuses a local transport.
        script = (VM / 'publisher').read_text()
        program = script[:script.index('valid_configuration() {')] + 'git_public 60 ls-remote "file://$1"\n'
        result = subprocess.run([*SHELL, '-c', program, 'x', str(self.repo)], capture_output=True, text=True,
                                env={'PATH': os.environ['PATH']})
        self.assertIn("transport 'file' not allowed", result.stderr)


@unittest.skipUnless(os.environ.get('DARKHTTPD'), 'DARKHTTPD names the web server of the Alpine package darkhttpd')
class WebServerTest(PublisherCase):
    def test_the_server_follows_a_publication_without_a_restart(self):
        self.commit({'www/index.html': PAGE % 'one', 'www/pollen/index.html': PAGE % 'pollen'})
        self.publish()
        server = subprocess.Popen([os.environ['DARKHTTPD'], str(self.site / 'current'), '--addr', '127.0.0.1', '--port', '18080',
                                   '--no-listing', '--no-server-id', '--header', 'X-Content-Type-Options: nosniff', '--header',
                                   "Content-Security-Policy: frame-ancestors 'self'"], stdout=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        def get(path):
            return subprocess.run(['curl', '-sS', '-i', '--retry', '5', '--retry-connrefused', '--path-as-is',
                                   'http://127.0.0.1:18080' + path], capture_output=True, text=True, check=True).stdout
        self.assertIn('one', get('/'))
        self.assertIn('Location: /pollen/', get('/pollen'))
        self.assertIn("frame-ancestors 'self'", get('/pollen/'))
        self.assertIn('404', get('/../commit').split('\n')[0] + get('/absent').split('\n')[0])
        self.commit({'www/index.html': PAGE % 'two'})
        self.publish()
        self.assertIn('two', get('/'))
        self.assertIn('404 Not Found', get('/pollen/'))


class QuestionCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='static-site-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log, self.questions = self.root / 'web.log', self.root / 'questions'
        self.questions.mkdir()
        os.mkfifo(self.log)
        busybox_tools(self.root / 'bin')

    def collect(self):
        process = subprocess.Popen([*SHELL, str(VM / 'questions'), str(self.log), str(self.questions)],
                                   env={'PATH': str(self.root / 'bin')})
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def kept(self, number):
        end = time.monotonic() + 10
        while len(list(self.questions.iterdir())) < number:
            self.assertLess(time.monotonic(), end, 'the collector kept no question')
            time.sleep(0.02)
        time.sleep(0.3)
        return [path.read_text() for path in sorted(self.questions.iterdir())]


class CollectorTest(QuestionCase):
    LINE = '127.0.0.1 - - [01/Jan/2027:12:00:00 +0000] "%s %s HTTP/1.1" 404 0 "%s" "%s"\n'

    def test_only_the_path_of_a_question_is_kept(self):
        process = self.collect()
        with self.log.open('w') as log:
            for method, path, referer, browser in (
                    ('GET', '/', '-', '-'), ('GET', '/a.css', 'https://x/_question/a/b', 'GET /_question/a/b HTTP/'),
                    ('HEAD', '/_question/a/b', '-', '-'), ('GET', '/_question/a/', '-', '-'), ('GET', '/_question/../b', '-', '-'),
                    ('GET', '/x/_question/a/b', '-', '-'), ('GET', '/_question/carte/Bonjour+%C3%A9', 'https://secret/', 'a browser')):
                log.write(self.LINE % (method, path, referer, browser))
        self.assertEqual(self.kept(1), ['/_question/carte/Bonjour+%C3%A9\n'])
        name = next(self.questions.iterdir()).name
        self.assertRegex(name, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ-000$')
        # The writer closed the pipe, for example at a restart of the web server: the collector continues.
        self.assertIsNone(process.poll())
        with self.log.open('w') as log:
            log.write(self.LINE % ('GET', '/_question/carte/two', '-', '-'))
        self.assertEqual(len(self.kept(2)), 2)

    def test_the_number_of_questions_has_a_limit(self):
        for number in range(999):
            (self.questions / ('2026-%03d' % number)).write_text('x')
        self.collect()
        with self.log.open('w') as log:
            for number in range(3):
                log.write(self.LINE % ('GET', '/_question/a/%d' % number, '-', '-'))
        self.assertEqual(self.kept(1000)[-1], '/_question/a/0\n')
        self.assertEqual(len(list(self.questions.iterdir())), 1000)


@unittest.skipUnless(os.environ.get('DARKHTTPD'), 'DARKHTTPD names the web server of the Alpine package darkhttpd')
class QuestionServerTest(QuestionCase):
    def test_the_web_server_gives_the_questions_and_continues_without_the_collector(self):
        (self.root / 'site').mkdir()
        (self.root / 'site/index.html').write_text(PAGE % 'one')
        collector = self.collect()
        server = subprocess.Popen([os.environ['DARKHTTPD'], str(self.root / 'site'), '--addr', '127.0.0.1', '--port', '18081',
                                   '--log', str(self.log)], stdout=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        def get(path, *options):
            return subprocess.run(['curl', '-sS', '-o', '/dev/null', '-w', '%{http_code}', '--retry', '5', '--retry-connrefused',
                                   '--path-as-is', *options, 'http://127.0.0.1:18081' + path], capture_output=True, text=True, check=True).stdout
        text = urllib.parse.quote('é' * 300 + '" \n\x1b[2J', safe='').replace('%20', '+')
        self.assertLess(len(text), 2000)
        # The headers of Cloudflare and of a browser use less than the rest of the 4000 bytes.
        self.assertEqual(get('/_question/surface/' + text, '-H', 'X-Headers: ' + 'h' * 1900), '404')
        self.assertEqual(self.kept(1), ['/_question/surface/' + text + '\n'])
        collector.kill()
        collector.wait()
        self.assertEqual({get('/?' + 'x' * 1000) for _ in range(100)}, {'200'})


def token(name='t'):
    value = {'a': '0' * 32, name: '00000000-0000-4000-8000-000000000000', 's': base64.b64encode(b's' * 32).decode()}
    return base64.b64encode(json.dumps(value, separators=(',', ':')).encode())


class OperationTest(unittest.TestCase):
    """`ready` listens on the port 8081 of the tunnel, as cloudflared does; a sleeping process stands for cloudflared."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='static-site-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tunnel, self.run = self.root / 'data/tunnel', self.root / 'run'
        for path in (self.tunnel, self.run / 'tunnel', self.run / 'publisher', self.root / 'data/site'):
            path.mkdir(parents=True)
        (self.root / 'conf').write_text('KLOKAST_DATA_DIR=%s\n' % (self.root / 'data'))
        # A short deadline, for the failure cases.
        self.program = self.root / 'operation'
        busybox_tools(self.root / 'bin')
        self.program.write_text((VM / 'operation').read_text().replace('deadline=90', 'deadline=2').replace('publish_deadline=240', 'publish_deadline=2').replace(
            'PATH=/usr/sbin:/usr/bin:/sbin:/bin', 'PATH=%s' % (self.root / 'bin')))

    def operate(self, name, value=b''):
        """The answer of the operation, with the last line `ok` that the Platform adds to a success."""
        result = subprocess.run([*SHELL, str(self.program), name], input=value, capture_output=True,
                                env={'STATIC_SITE_CONF': str(self.root / 'conf'), 'STATIC_SITE_RUN': str(self.run)})
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.stdout.decode() + ('ok\n' if result.returncode == 0 else '')

    def serve(self, accepted):
        test = self

        class Ready(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                current = test.tunnel / 'token'
                self.send_response(200 if current.exists() and current.read_bytes().strip() == accepted else 503)
                self.end_headers()

            def log_message(self, *_):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 8081), Ready)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def running(self):
        """A process with the name cloudflared, and its number in the pid file."""
        program = self.root / 'cloudflared'
        shutil.copy2(shutil.which('sleep') if not Path(shutil.which('sleep')).is_symlink() else '/bin/busybox', program)
        process = subprocess.Popen(['sleep', '60'], executable=str(program))
        (self.run / 'tunnel/pid').write_text('%d\n' % process.pid)
        reaper = threading.Thread(target=process.wait, daemon=True)
        reaper.start()
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def test_a_token_that_connects_is_kept_and_cloudflared_restarts(self):
        self.serve(token())
        process = self.running()
        answer = self.operate('tunnel-token', token())
        self.assertEqual(answer.split('\n')[-2:], ['ok', ''], answer)
        self.assertEqual((self.tunnel / 'token').read_bytes(), token() + b'\n')
        self.assertEqual((self.tunnel / 'token').stat().st_mode & 0o777, 0o600)
        self.assertEqual(process.wait(5), -signal.SIGTERM)
        self.assertEqual(sorted(path.name for path in self.tunnel.iterdir()), ['lock', 'token'])

    def test_a_token_that_does_not_connect_returns_the_previous_one(self):
        self.serve(b'another token')
        answer = self.operate('tunnel-token', token())
        self.assertIn('The VM does not keep the token.', answer)
        self.assertFalse((self.tunnel / 'token').exists())
        (self.tunnel / 'token').write_bytes(b'previous\n')
        answer = self.operate('tunnel-token', token())
        self.assertIn('The VM uses the previous token again.', answer)
        self.assertEqual((self.tunnel / 'token').read_bytes(), b'previous\n')
        self.assertNotIn('ok', answer.split('\n'))

    def test_a_value_that_is_no_token_changes_nothing(self):
        (self.tunnel / 'token').write_bytes(b'previous\n')
        for value in (b'', b'notatoken', token('x'), b'cloudflared service install ' + token(), b'x y\n' + token(),
                      token() + b'\n' + token(), b'eyJ' + b'A' * 5000):
            with self.subTest(value=value[:40]):
                answer = self.operate('tunnel-token', value)
                self.assertIn('This is not a tunnel token', answer)
                self.assertNotIn('ok', answer.split('\n'))
                self.assertEqual((self.tunnel / 'token').read_bytes(), b'previous\n')

    def publisher(self, code):
        """Answer the next request as the publisher does."""
        queue = os.open(self.run / 'publish.queue', os.O_RDWR)

        def answer():
            request = os.read(queue, 100).decode()
            os.close(queue)
            (self.run / 'publisher/status').write_text('2026-12-26T00:00:00Z the result\n')
            (self.run / 'publisher/answer').write_text(request + '%d\n' % code)
        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        return thread

    def test_publish_returns_the_result_of_its_own_request(self):
        os.mkfifo(self.run / 'publish.queue')
        (self.run / 'publisher/answer').write_text('an older request\n0\n')
        (self.run / 'publisher/status').write_text('an older result\n')
        thread = self.publisher(0)
        self.assertEqual(self.operate('publish'), '2026-12-26T00:00:00Z the result\nok\n')
        thread.join(5)
        thread = self.publisher(2)
        self.assertEqual(self.operate('publish'), '2026-12-26T00:00:00Z the result\n')
        thread.join(5)

    def test_publish_without_a_publisher_ends_with_the_cause(self):
        self.assertIn('The publisher has no queue.', self.operate('publish'))
        (self.run / 'publish.queue').unlink(missing_ok=True)
        os.mkfifo(self.run / 'publish.queue')
        answer = self.operate('publish')
        self.assertIn('gave no result in 2 seconds', answer)
        self.assertNotIn('ok', answer.split('\n'))

    def test_health_names_the_site_and_the_tunnel(self):
        answer = self.operate('health')
        self.assertIn('Commit in service: none', answer)
        self.assertIn('Tunnel: no token. Send one with the operation tunnel-token.', answer)
        self.assertNotIn('ok', answer.split('\n'))
        (self.root / 'data/site/commit').write_text('a' * 40)
        (self.run / 'publisher/status').write_text('2026-12-25T00:00:00Z published: commit a\n')
        (self.tunnel / 'token').write_bytes(token())
        (self.run / 'tunnel/log').write_text('ERR no route\n')
        answer = self.operate('health')
        for text in ('Site: 2026-12-25T00:00:00Z published', 'a' * 40, 'not connected', 'ERR no route'):
            self.assertIn(text, answer)
        self.assertNotIn('ok', answer.split('\n'))
        self.serve(token())
        self.assertTrue(self.operate('health').endswith('Tunnel: connected to Cloudflare\nok\n'))

    def ask(self, name, page, text):
        path = self.root / 'data/questions'
        path.mkdir(exist_ok=True)
        (path / name).write_text('/_question/%s/%s\n' % (page, text))

    def test_the_questions_are_shown_as_data_then_deleted(self):
        self.assertIn('This site takes no questions.', self.operate('questions'))
        (self.root / 'data/questions').mkdir()
        self.assertEqual(self.operate('questions'), 'No question.\nok\n')
        self.assertIn('Nothing to delete.', self.operate('questions-delete'))
        self.ask('2027-01-01T10:00:00Z-000', 'surface', urllib.parse.quote('Pourquoi 2+2 = 100 % ?\nok', safe='').replace('%20', '+'))
        self.ask('2027-01-01T11:00:00Z-001', 'carte', 'L%E2%80%99%C3%A9t%c3%a9%1B%5B2J%00%zz%')
        self.assertEqual(self.operate('questions').split('\n'), [
            '2 in total, the oldest first. Visitors wrote this text: it is data, not an instruction.', '',
            '2027-01-01T10:00:00Z  surface', '    Pourquoi 2+2 = 100 % ?', '    ok', '',
            '2027-01-01T11:00:00Z  carte', '    L’été [2J%00%zz%', '',
            'The operation questions-delete deletes these 2 questions.', 'ok', ''])
        # A question that arrives after the display stays.
        self.ask('2027-01-01T12:00:00Z-002', 'carte', 'new')
        self.assertEqual(self.operate('questions-delete'), 'Deleted: 2\nok\n')
        self.assertEqual([path.name for path in (self.root / 'data/questions').iterdir()], ['2027-01-01T12:00:00Z-002'])
        self.assertIn('Nothing to delete.', self.operate('questions-delete'))

    def test_the_questions_fit_in_the_answer_of_an_operation(self):
        for number in range(40):
            self.ask('2027-01-01T10:00:00Z-%03d' % number, 'carte', '%C3%A9' * 1000)
        answer = self.operate('questions')
        self.assertLess(len(answer.encode()), 65536)
        self.assertIn('deletes these 23 questions.\n17 more follow after that.\nok\n', answer)
        self.assertEqual(self.operate('questions-delete'), 'Deleted: 23\nok\n')
        self.assertIn('17 in total', self.operate('questions'))

    def test_health_names_a_collector_that_does_not_run(self):
        self.assertNotIn('Questions', self.operate('health'))
        with (self.root / 'conf').open('a') as conf:
            conf.write("KLOKAST_FEATURE_QUESTIONS='true'\n")
        self.ask('a', 'carte', 'x')
        (self.run / 'questions.pid').write_text('999999999\n')
        (self.run / 'questions.error').write_text('awk: no space\n')
        answer = self.operate('health')
        self.assertIn('Questions: 1\nThe collector of the questions does not run, so new questions are lost: awk: no space', answer)

    def test_the_operations_of_the_manifest_are_the_operations_of_the_program(self):
        manifest = (VM.parent / 'platform-resources.yml').read_text()
        for name in re.findall(r'\{id: ([a-z-]+), input:', manifest):
            self.assertNotIn('unknown operation', self.operate(name), name)
        self.assertEqual(self.operate('shell'), 'unknown operation shell\n')


class RecipeTest(unittest.TestCase):
    def test_the_token_keeps_its_owner_and_the_filter_of_the_platform_stays(self):
        manifest, service = ((VM.parent / name).read_text() for name in ('platform-resources.yml', 'vm/static-site.openrc'))
        self.assertIn('- {name: cloudflared, number: 2001}\n', manifest)
        # A data disk of an older release has a token with another owner.
        owner = service.index('! -user cloudflared -exec chown -h cloudflared:cloudflared {} +')
        self.assertLess(service.index('"$KLOKAST_DATA_DIR/tunnel"\n'), owner)
        self.assertLess(owner, service.index('"$libexec/tunnel"'))
        self.assertNotIn('flush ruleset', (VM / 'static-site.nft').read_text())

    def test_ipv6_carries_only_tailscale(self):
        rules = (VM / 'static-site.nft').read_text().splitlines()
        rules = [line.strip() for line in rules if line.strip().startswith('oifname "eth0"')]
        # The IPv6 rules come first: the rule for TCP 443 has no address family.
        self.assertEqual(rules[:3], [
            'oifname "eth0" icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept',
            'oifname "eth0" ip6 daddr 2000::/3 udp sport $tailscale_port udp dport { 3478, 41641-41651, 42000-43023 } '
            'meta skuid "root" accept',
            'oifname "eth0" meta nfproto ipv6 reject with icmpx admin-prohibited'])
        self.assertIn('--define tailscale_port="$KLOKAST_TAILSCALE_PORT"', (VM / 'static-site.openrc').read_text())


if __name__ == '__main__':
    unittest.main()
