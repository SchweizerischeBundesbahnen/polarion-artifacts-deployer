import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'polarion-artifacts-deployer' / 'polarion-artifacts-deployer.py'

# The file name has hyphens, so a plain import cannot load it.
_spec = importlib.util.spec_from_file_location('polarion_artifacts_deployer', SCRIPT)
deployer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deployer)

MVN = '/opt/maven/bin/mvn'


def deployer_args(settings_path=None, repository_id=None, repository_url=None, mvn_action='install'):
    return argparse.Namespace(settings_path=settings_path, repository_id=repository_id,
                              repository_url=repository_url, mvn_action=mvn_action)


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


if __name__ == '__main__':
    unittest.main()
