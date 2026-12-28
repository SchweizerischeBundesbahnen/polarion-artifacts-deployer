import argparse
import base64
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'polarion-artifacts-deployer' / 'polarion-artifacts-deployer.py'

# The file name has hyphens, so a plain import cannot load it.
_spec = importlib.util.spec_from_file_location('polarion_artifacts_deployer', SCRIPT)
deployer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deployer)

MVN = '/opt/maven/bin/mvn'


def deployer_args(settings_path=None, repository_id=None, repository_url=None, mvn_action='install',
                  skip_existing=False, lowercase_artifact_ids=False):
    return argparse.Namespace(settings_path=settings_path, repository_id=repository_id,
                              repository_url=repository_url, mvn_action=mvn_action, skip_existing=skip_existing,
                              lowercase_artifact_ids=lowercase_artifact_ids)


class DeployerTestCase(unittest.TestCase):
    """Runs the script functions against a temporary directory, with mvn and its lookup mocked."""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_dir = Path(temp_dir.name)
        self.pom_file = self.temp_dir / 'pom.xml'

        self.patch(deployer.tempfile, 'gettempdir', return_value=str(self.temp_dir))
        self.which = self.patch(deployer.shutil, 'which', return_value=MVN)
        self.run = self.patch(deployer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))
        self.patch(deployer, 'args', new=deployer_args(), create=True)
        self.patch(sys, 'stdout', new_callable=unittest.mock.MagicMock)

    def patch(self, target, attribute, **kwargs):
        patcher = unittest.mock.patch.object(target, attribute, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def mvn_command(self, call_index=0):
        return self.run.call_args_list[call_index].args[0]


class ExecuteMvnCommandTest(DeployerTestCase):

    def test_passes_every_coordinate_as_one_argument(self):
        deployer.execute_mvn_command('install', '/polarion home/plugins/core.jar', 'com.polarion', 'core', '2606')

        self.assertEqual([MVN, 'install:install-file', '-Dfile=/polarion home/plugins/core.jar',
                          '-DgroupId=com.polarion', '-DartifactId=core', '-Dversion=2606', '-Dpackaging=jar',
                          '-DgeneratePom=false', f'-DpomFile={self.pom_file}'], self.mvn_command())

    def test_runs_without_a_shell(self):
        deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertNotIn('shell', self.run.call_args.kwargs)

    def test_uses_the_deploy_goal_for_deploy(self):
        deployer.execute_mvn_command('deploy', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertEqual('deploy:deploy-file', self.mvn_command()[1])

    def test_adds_the_settings_and_repository_options(self):
        deployer.args = deployer_args(settings_path='/my settings.xml', repository_id='private',
                                      repository_url='https://repo.example.com/maven')

        deployer.execute_mvn_command('deploy', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertEqual(['--settings', '/my settings.xml', '-DrepositoryId=private',
                          '-Durl=https://repo.example.com/maven'], self.mvn_command()[-4:])

    def test_returns_the_dependency_xml(self):
        dependency = deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertEqual('<dependency>\n'
                         '    <groupId>com.polarion</groupId>\n'
                         '    <artifactId>core</artifactId>\n'
                         '    <version>2606</version>\n'
                         '    <scope>provided</scope>\n'
                         '    <type>jar</type>\n'
                         '</dependency>', dependency)

    def test_writes_the_pom_that_mvn_reads(self):
        pom_contents = []
        self.run.side_effect = lambda command, **kwargs: (pom_contents.append(self.pom_file.read_text()),
                                                          subprocess.CompletedProcess(command, 0))[1]

        deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertIn('<groupId>com.polarion</groupId>', pom_contents[0])
        self.assertIn('<artifactId>core</artifactId>', pom_contents[0])
        self.assertIn('<version>2606</version>', pom_contents[0])

    def test_removes_the_pom_after_a_success(self):
        deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertFalse(self.pom_file.exists())

    def test_exits_with_the_return_code_of_mvn(self):
        self.run.return_value = subprocess.CompletedProcess([], 3)

        with self.assertRaises(SystemExit) as raised:
            deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertEqual(3, raised.exception.code)

    def test_removes_the_pom_after_a_failure(self):
        self.run.return_value = subprocess.CompletedProcess([], 1)

        with self.assertRaises(SystemExit):
            deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertFalse(self.pom_file.exists())

    def test_leaves_no_pom_when_mvn_is_not_on_the_path(self):
        self.which.return_value = None

        with self.assertRaises(SystemExit):
            deployer.execute_mvn_command('install', 'core.jar', 'com.polarion', 'core', '2606')

        self.assertFalse(self.pom_file.exists())


class MvnExecutableTest(DeployerTestCase):

    def test_returns_mvn_from_the_path(self):
        self.assertEqual(MVN, deployer.mvn_executable())

    def test_exits_when_mvn_is_not_on_the_path(self):
        self.which.return_value = None

        with self.assertRaises(SystemExit) as raised:
            deployer.mvn_executable()

        self.assertEqual('mvn not found on PATH', raised.exception.code)


class PluginsTest(DeployerTestCase):

    def setUp(self):
        super().setUp()
        self.plugins = self.temp_dir / 'polarion' / 'plugins'
        self.plugins.mkdir(parents=True)
        self.patch(deployer, 'polarion_plugins_path', new=str(self.plugins), create=True)

    def test_deploys_the_jars_of_a_bundle_under_the_group_of_the_bundle(self):
        bundle = self.plugins / 'com.polarion.core_3.26.6'
        bundle.mkdir()
        (bundle / 'core.jar').touch()
        (bundle / 'readme.txt').touch()
        dependencies = []

        deployer.process_bundles_folders(['com.polarion.core_3.26.6'], '2606', dependencies)

        self.assertEqual(1, self.run.call_count)
        self.assertIn('-DgroupId=com.polarion.core', self.mvn_command())
        self.assertIn('-DartifactId=core', self.mvn_command())
        self.assertEqual(1, len(dependencies))

    def test_deploys_a_jar_in_plugins_as_a_thirdparty_artifact(self):
        dependencies = []

        deployer.process_bundles_jars(['library.jar'], '2606', dependencies)

        self.assertIn(f'-Dfile={self.plugins}{os.sep}library.jar', self.mvn_command())
        self.assertIn('-DgroupId=com.polarion.thirdparty', self.mvn_command())
        self.assertIn('-DartifactId=library', self.mvn_command())
        self.assertEqual(1, len(dependencies))

    def test_deploys_an_exported_nested_jar_under_the_group_of_the_bundle(self):
        bundle = self.plugins / 'com.polarion.platform.guice_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: guice.jar,lib/guice_7.0.0.jar\n'
                               'Export-Package: com.google.inject\n')
        write_jar(bundle / 'lib' / 'guice_7.0.0.jar', 'com/google/inject/Guice.class')
        dependencies = []

        deployer.process_nested_jars(['com.polarion.platform.guice_3.26.12'], '2612', dependencies)

        self.assertEqual(1, self.run.call_count)
        self.assertIn(f'-Dfile={bundle}{os.sep}lib{os.sep}guice_7.0.0.jar', self.mvn_command())
        self.assertIn('-DgroupId=com.polarion.platform.guice', self.mvn_command())
        self.assertIn('-DartifactId=guice_7.0.0', self.mvn_command())
        self.assertEqual(1, len(dependencies))

    def test_skips_a_nested_jar_with_the_coordinates_of_a_root_jar(self):
        bundle = self.plugins / 'com.polarion.example_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: api.jar,lib/api.jar\n'
                               'Export-Package: com.example\n')
        write_jar(bundle / 'api.jar', 'com/example/Root.class')
        write_jar(bundle / 'lib' / 'api.jar', 'com/example/Nested.class')
        dependencies = []

        deployer.process_nested_jars(['com.polarion.example_3.26.12'], '2612', dependencies)

        self.assertEqual(0, self.run.call_count)
        self.assertEqual([], dependencies)

    def test_drops_the_snapshot_suffix_from_the_artifact_id_of_a_bundle_jar(self):
        bundle = self.plugins / 'com.polarion.core_3.26.12'
        bundle.mkdir()
        (bundle / 'core-SNAPSHOT.jar').touch()

        deployer.process_bundles_folders(['com.polarion.core_3.26.12'], '2612', [])

        self.assertIn('-DartifactId=core', self.mvn_command())

    def test_drops_the_snapshot_suffix_from_the_artifact_id_of_a_thirdparty_jar(self):
        deployer.process_bundles_jars(['library-SNAPSHOT.jar'], '2612', [])

        self.assertIn('-DartifactId=library', self.mvn_command())

    def test_drops_the_snapshot_suffix_from_the_artifact_id_of_a_nested_jar(self):
        bundle = self.plugins / 'com.polarion.core.util_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: util.jar,lib/jtidy-r8-SNAPSHOT.jar\n'
                               'Export-Package: org.w3c.tidy\n')
        write_jar(bundle / 'lib' / 'jtidy-r8-SNAPSHOT.jar', 'org/w3c/tidy/Tidy.class')

        deployer.process_nested_jars(['com.polarion.core.util_3.26.12'], '2612', [])

        self.assertIn('-DartifactId=jtidy-r8', self.mvn_command())

    def use_lowercase_artifact_ids(self):
        self.patch(deployer, 'args', new=deployer_args(lowercase_artifact_ids=True), create=True)

    def test_keeps_the_case_of_the_artifact_id_by_default(self):
        deployer.process_bundles_jars(['com.zaxxer.hikariCP_6.3.0.jar'], '2612', [])

        self.assertIn('-DartifactId=com.zaxxer.hikariCP_6.3.0', self.mvn_command())

    def test_lowercases_the_artifact_id_of_a_bundle_jar(self):
        self.use_lowercase_artifact_ids()
        bundle = self.plugins / 'com.siemens.polarion.rt.ui_3.26.12'
        bundle.mkdir()
        (bundle / 'rtUi.jar').touch()

        deployer.process_bundles_folders(['com.siemens.polarion.rt.ui_3.26.12'], '2612', [])

        self.assertIn('-DartifactId=rtui', self.mvn_command())

    def test_lowercases_the_artifact_id_of_a_thirdparty_jar(self):
        self.use_lowercase_artifact_ids()

        deployer.process_bundles_jars(['com.zaxxer.hikariCP_6.3.0.jar'], '2612', [])

        self.assertIn('-DartifactId=com.zaxxer.hikaricp_6.3.0', self.mvn_command())

    def test_lowercases_the_artifact_id_of_a_nested_jar(self):
        self.use_lowercase_artifact_ids()
        bundle = self.plugins / 'com.polarion.example_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: lib/variantSolver.jar\n'
                               'Export-Package: com.example\n')
        write_jar(bundle / 'lib' / 'variantSolver.jar', 'com/example/Solver.class')

        deployer.process_nested_jars(['com.polarion.example_3.26.12'], '2612', [])

        self.assertIn('-DartifactId=variantsolver', self.mvn_command())

    def test_skips_a_nested_jar_whose_lowercase_name_is_used_by_a_bundle_jar(self):
        self.use_lowercase_artifact_ids()
        bundle = self.plugins / 'com.polarion.example_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: Api.jar,lib/api.jar\n'
                               'Export-Package: com.example\n')
        write_jar(bundle / 'Api.jar', 'com/example/A.class')
        write_jar(bundle / 'lib' / 'api.jar', 'com/example/B.class')

        deployer.process_nested_jars(['com.polarion.example_3.26.12'], '2612', [])

        self.assertEqual(0, self.run.call_count)

    def test_skips_a_second_bundle_jar_with_the_same_artifact_id(self):
        bundle = self.plugins / 'com.polarion.core_3.26.12'
        bundle.mkdir()
        (bundle / 'core.jar').touch()
        (bundle / 'core-SNAPSHOT.jar').touch()
        dependencies = []

        deployer.process_bundles_folders(['com.polarion.core_3.26.12'], '2612', dependencies)

        self.assertEqual(1, self.run.call_count)
        self.assertEqual(1, len(dependencies))

    def test_skips_a_second_thirdparty_jar_whose_lowercase_artifact_id_is_used(self):
        self.use_lowercase_artifact_ids()
        dependencies = []

        deployer.process_bundles_jars(['Api.jar', 'api.jar'], '2612', dependencies)

        self.assertEqual(1, self.run.call_count)
        self.assertIn(f'-Dfile={self.plugins}{os.sep}Api.jar', self.mvn_command())
        self.assertEqual(1, len(dependencies))

    def test_skips_a_second_nested_jar_with_the_same_file_name(self):
        bundle = self.plugins / 'com.polarion.example_3.26.12'
        write_manifest(bundle, 'Bundle-ClassPath: a/api.jar,b/api.jar\n'
                               'Export-Package: com.example\n')
        write_jar(bundle / 'a' / 'api.jar', 'com/example/A.class')
        write_jar(bundle / 'b' / 'api.jar', 'com/example/B.class')
        dependencies = []

        deployer.process_nested_jars(['com.polarion.example_3.26.12'], '2612', dependencies)

        self.assertEqual(1, self.run.call_count)
        self.assertIn(f'-Dfile={bundle}{os.sep}a{os.sep}api.jar', self.mvn_command())


class ArtifactIdTest(unittest.TestCase):

    def test_drops_the_jar_extension(self):
        self.assertEqual('core', deployer.artifact_id_of('core.jar'))

    def test_drops_a_snapshot_suffix(self):
        # A repository reads <artifactId>-SNAPSHOT/maven-metadata.xml as the metadata of a snapshot version.
        self.assertEqual('jtidy-r8', deployer.artifact_id_of('jtidy-r8-SNAPSHOT.jar'))

    def test_keeps_snapshot_inside_the_name(self):
        self.assertEqual('a-SNAPSHOT-b', deployer.artifact_id_of('a-SNAPSHOT-b.jar'))

    def test_keeps_the_case_by_default(self):
        self.assertEqual('rtUi', deployer.artifact_id_of('rtUi.jar'))

    def test_lowercases_on_request(self):
        self.assertEqual('rtui', deployer.artifact_id_of('rtUi.jar', lowercase=True))

    def test_drops_the_snapshot_suffix_before_lowercasing(self):
        self.assertEqual('jtidy-r8', deployer.artifact_id_of('jtidy-r8-SNAPSHOT.jar', lowercase=True))


SETTINGS = '''<?xml version="1.0" encoding="UTF-8"?>
<settings xmlns="http://maven.apache.org/SETTINGS/1.2.0">
    <servers>
        <server>
            <id>other</id>
            <username>other-user</username>
            <password>other-password</password>
        </server>
        <server>
            <id>{server_id}</id>
            {credentials}
        </server>
    </servers>
</settings>
'''


class SkipExistingTest(DeployerTestCase):

    def setUp(self):
        super().setUp()
        self.urlopen = self.patch(deployer.urllib.request, 'urlopen')
        self.responses = []
        self.requests = []
        self.urlopen.side_effect = self.respond

    def respond(self, request, timeout):
        self.requests.append(request)
        status = self.responses.pop(0)
        if isinstance(status, Exception):
            raise status
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = status
        return response

    def use_settings(self, credentials, server_id='repo', **arguments):
        settings = self.temp_dir / 'settings.xml'
        settings.write_text(SETTINGS.format(server_id=server_id, credentials=credentials))
        defaults = {'settings_path': str(settings), 'repository_id': 'repo',
                    'repository_url': 'https://repo.example/maven/', 'mvn_action': 'deploy', 'skip_existing': True}
        defaults.update(arguments)
        self.patch(deployer, 'args', new=deployer_args(**defaults), create=True)
        self.patch(deployer, '_auth_headers_cache', new=None, create=True)

    def test_sends_basic_auth_from_the_username_and_password_of_the_server(self):
        self.patch(os, 'environ', new={'REPO_USER': 'user', 'REPO_PASS': 'p@ss:word'})
        self.use_settings('<username>${env.REPO_USER}</username><password>${env.REPO_PASS}</password>')
        self.responses = [200, 200]

        deployer.missing_files('com.polarion.core', 'core', '2612')

        expected = 'Basic ' + base64.b64encode(b'user:p@ss:word').decode()
        self.assertEqual(expected, self.requests[0].get_header('Authorization'))

    def test_sends_the_http_headers_of_the_server(self):
        self.patch(os, 'environ', new={'TOKEN': 'secret'})
        self.use_settings('<configuration><httpHeaders><property><name>X-JFrog-Art-Api</name>'
                          '<value>${env.TOKEN}</value></property></httpHeaders></configuration>')
        self.responses = [200, 200]

        deployer.missing_files('com.polarion.core', 'core', '2612')

        self.assertEqual('secret', self.requests[0].get_header('X-jfrog-art-api'))

    def test_checks_the_jar_and_the_pom(self):
        self.use_settings('')
        self.responses = [200, 200]

        self.assertEqual([], deployer.missing_files('com.polarion.core', 'core', '2612'))

        self.assertEqual(['https://repo.example/maven/com/polarion/core/core/2612/core-2612.jar',
                          'https://repo.example/maven/com/polarion/core/core/2612/core-2612.pom'],
                         [request.full_url for request in self.requests])
        self.assertEqual('HEAD', self.requests[0].get_method())

    def test_reports_a_missing_pom(self):
        # An interrupted deploy leaves the jar without the pom.
        self.use_settings('')
        self.responses = [200, urllib.error.HTTPError('url', 404, 'Not Found', {}, None)]

        self.assertEqual(['pom'], deployer.missing_files('com.polarion.core', 'core', '2612'))

    def test_reports_a_missing_jar(self):
        self.use_settings('')
        self.responses = [urllib.error.HTTPError('url', 404, 'Not Found', {}, None), 200]

        self.assertEqual(['jar'], deployer.missing_files('com.polarion.core', 'core', '2612'))

    def test_deploys_both_files_when_the_jar_check_fails_on_the_network(self):
        # An unknown jar next to an existing pom must not look like a pom without its jar.
        self.use_settings('')
        self.responses = [urllib.error.URLError('timeout'), 200]

        self.assertEqual(['jar', 'pom'], deployer.missing_files('com.polarion.core', 'core', '2612'))

    def test_deploys_both_files_when_the_jar_check_gets_a_server_error(self):
        self.use_settings('')
        self.responses = [urllib.error.HTTPError('url', 500, 'Server Error', {}, None), 200]

        self.assertEqual(['jar', 'pom'], deployer.missing_files('com.polarion.core', 'core', '2612'))

    def test_reports_a_network_error_as_missing(self):
        self.use_settings('')
        self.responses = [urllib.error.URLError('refused'), urllib.error.URLError('refused')]

        self.assertEqual(['jar', 'pom'], deployer.missing_files('com.polarion.core', 'core', '2612'))

    def test_skips_mvn_for_an_existing_artifact(self):
        self.use_settings('')
        self.responses = [200, 200]

        dependency = deployer.execute_mvn_command('deploy', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        self.assertEqual(0, self.run.call_count)
        self.assertIn('<artifactId>core</artifactId>', dependency)

    def test_deploys_a_missing_artifact(self):
        self.use_settings('')
        self.responses = [urllib.error.HTTPError('url', 404, 'Not Found', {}, None), urllib.error.HTTPError('url', 404, 'Not Found', {}, None)]

        deployer.execute_mvn_command('deploy', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        self.assertEqual(1, self.run.call_count)
        self.assertIn('-Dfile=/plugins/core.jar', self.mvn_command())
        self.assertIn(f'-DpomFile={self.pom_file}', self.mvn_command())

    def test_deploys_only_the_pom_when_the_jar_is_already_there(self):
        # A repository that forbids redeployment rejects the jar again (HTTP 409), but takes the missing pom.
        self.use_settings('')
        self.responses = [200, urllib.error.HTTPError('url', 404, 'Not Found', {}, None)]

        deployer.execute_mvn_command('deploy', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        command = self.mvn_command()
        self.assertIn(f'-Dfile={self.pom_file}', command)
        self.assertIn('-Dpackaging=pom', command)
        self.assertNotIn('-Dfile=/plugins/core.jar', command)

    def test_stops_when_only_the_pom_is_already_there(self):
        # deploy-file would also send the pom embedded in the jar, which the repository rejects.
        self.use_settings('')
        self.responses = [urllib.error.HTTPError('url', 404, 'Not Found', {}, None), 200]

        with self.assertRaises(SystemExit) as stop:
            deployer.execute_mvn_command('deploy', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        self.assertIn('delete that version', str(stop.exception.code))
        self.assertEqual(0, self.run.call_count)
        self.assertFalse(self.pom_file.exists())

    def test_does_not_check_without_the_option(self):
        self.use_settings('', skip_existing=False)

        deployer.execute_mvn_command('deploy', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        self.assertEqual(0, self.urlopen.call_count)
        self.assertEqual(1, self.run.call_count)

    def test_does_not_check_for_install(self):
        self.use_settings('', mvn_action='install')

        deployer.execute_mvn_command('install', '/plugins/core.jar', 'com.polarion.core', 'core', '2612')

        self.assertEqual(0, self.urlopen.call_count)


class InterpolateEnvTest(unittest.TestCase):

    def test_replaces_a_placeholder(self):
        with unittest.mock.patch.dict(os.environ, {'NAME': 'value'}):
            self.assertEqual('a-value-b', deployer.interpolate_env('a-${env.NAME}-b'))

    def test_replaces_a_missing_variable_with_nothing(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual('ab', deployer.interpolate_env('a${env.MISSING}b'))

    def test_keeps_an_unclosed_placeholder(self):
        self.assertEqual('a${env.NAME', deployer.interpolate_env('a${env.NAME'))


def write_jar(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as jar:
        for entry in entries:
            jar.writestr(entry, b'')


def write_manifest(bundle, text):
    manifest = bundle / 'META-INF' / 'MANIFEST.MF'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(text)


class ManifestTest(unittest.TestCase):

    def test_unfolds_continuation_lines(self):
        headers = deployer.parse_manifest('Manifest-Version: 1.0\r\n'
                                          'Bundle-ClassPath: core.jar,lib/a\r\n'
                                          ' .jar\r\n')

        self.assertEqual('core.jar,lib/a.jar', headers['bundle-classpath'])

    def test_keeps_colons_in_the_value(self):
        headers = deployer.parse_manifest('Bundle-DocURL: https://example.com\n')

        self.assertEqual('https://example.com', headers['bundle-docurl'])

    def test_splits_clauses_and_drops_their_attributes(self):
        names = deployer.header_clause_names('a.b;version="1.0",c.d;uses:="x,y",e')

        self.assertEqual(['a.b', 'c.d', 'e'], names)

    def test_returns_no_clause_names_for_an_empty_header(self):
        self.assertEqual([], deployer.header_clause_names(''))

    def test_keeps_every_name_before_the_attributes_of_a_clause(self):
        names = deployer.header_clause_names('a.api;b.api;version="1.0",c.api')

        self.assertEqual(['a.api', 'b.api', 'c.api'], names)

    def test_removes_the_quotes_around_a_name(self):
        self.assertEqual(['lib/api.jar'], deployer.header_clause_names('"lib/api.jar"'))

    def test_keeps_an_equals_sign_inside_a_quoted_name(self):
        self.assertEqual(['lib=vendor/api.jar'], deployer.header_clause_names('"lib=vendor/api.jar"'))

    def test_does_not_end_a_quoted_value_at_an_escaped_quote(self):
        names = deployer.header_clause_names('a;note="x\\",y",com.example')

        self.assertEqual(['a', 'com.example'], names)

    def test_reads_only_the_main_section(self):
        headers = deployer.parse_manifest('Export-Package: com.example\n'
                                          '\n'
                                          'Name: com/example/A.class\n'
                                          'Export-Package: other\n')

        self.assertEqual('com.example', headers['export-package'])


class ExportedNestedJarsTest(unittest.TestCase):

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.bundle = Path(temp_dir.name) / 'com.polarion.alm.wiki_3.26.12'
        self.bundle.mkdir()

    def test_selects_a_listed_jar_with_an_exported_package(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: sidecar.jar,web/lib/xwiki.jar\n'
                                    'Export-Package: com.xpn.xwiki;uses:="a,b"\n')
        write_jar(self.bundle / 'web' / 'lib' / 'xwiki.jar', 'com/xpn/xwiki/XWiki.class')

        self.assertEqual([os.path.join('web', 'lib', 'xwiki.jar')], deployer.exported_nested_jars(str(self.bundle)))

    def test_reads_header_names_in_any_case(self):
        write_manifest(self.bundle, 'bundle-classpath: lib/api.jar\n'
                                    'EXPORT-PACKAGE: com.example\n')
        write_jar(self.bundle / 'lib' / 'api.jar', 'com/example/A.class')

        self.assertEqual([os.path.join('lib', 'api.jar')], deployer.exported_nested_jars(str(self.bundle)))

    def test_skips_a_listed_jar_without_an_exported_package(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: lib/private.jar\n'
                                    'Export-Package: com.polarion.api\n')
        write_jar(self.bundle / 'lib' / 'private.jar', 'org/example/Hidden.class')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))

    def test_skips_a_jar_that_is_not_on_the_bundle_classpath(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: sidecar.jar\n'
                                    'Export-Package: com.xpn.xwiki\n')
        write_jar(self.bundle / 'lib' / 'unlisted.jar', 'com/xpn/xwiki/XWiki.class')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))

    def test_skips_the_root_jars_that_the_bundle_pass_installs(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: sidecar.jar\n'
                                    'Export-Package: com.polarion.wiki\n')
        write_jar(self.bundle / 'sidecar.jar', 'com/polarion/wiki/Wiki.class')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))

    def test_skips_a_listed_jar_that_does_not_exist(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: lib/missing.jar\n'
                                    'Export-Package: com.polarion.api\n')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))

    def test_ignores_packages_under_meta_inf(self):
        write_manifest(self.bundle, 'Bundle-ClassPath: lib/multi.jar\n'
                                    'Export-Package: com.example\n')
        write_jar(self.bundle / 'lib' / 'multi.jar', 'META-INF/versions/11/com/example/A.class')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))

    def test_returns_nothing_for_a_bundle_without_a_manifest(self):
        write_jar(self.bundle / 'lib' / 'a.jar', 'com/example/A.class')

        self.assertEqual([], deployer.exported_nested_jars(str(self.bundle)))


class CommandLineTest(unittest.TestCase):
    """Runs the script as a process, for the checks that happen before any mvn call."""

    def run_script(self, *arguments):
        return subprocess.run([sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, check=False)

    def test_rejects_a_version_with_shell_characters(self):
        result = self.run_script('--polarion-home', '/nowhere', '--polarion-version', '2606; touch /tmp/x')

        self.assertEqual(2, result.returncode)
        self.assertIn('invalid Polarion version', result.stderr)

    def test_rejects_a_version_that_looks_like_an_option(self):
        result = self.run_script('--polarion-home', '/nowhere', '--polarion-version=-Dfoo')

        self.assertEqual(2, result.returncode)
        self.assertIn('invalid Polarion version', result.stderr)

    def test_accepts_a_version_with_a_build_suffix(self):
        with tempfile.TemporaryDirectory() as polarion_home:
            result = self.run_script('--polarion-home', polarion_home, '--polarion-version', '2410-1.0_rc')

        self.assertEqual(0, result.returncode, result.stderr)

    def test_accepts_the_lowercase_artifact_ids_option(self):
        with tempfile.TemporaryDirectory() as polarion_home:
            result = self.run_script('--polarion-home', polarion_home, '--polarion-version', '2612',
                                     '--lowercase-artifact-ids')

        self.assertEqual(0, result.returncode, result.stderr)


if __name__ == '__main__':
    unittest.main()
