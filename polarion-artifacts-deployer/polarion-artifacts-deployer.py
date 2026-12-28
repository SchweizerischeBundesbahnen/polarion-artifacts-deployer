#!/usr/bin/env python3

import argparse
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile

"""
# basic usage:
python ./polarion-artifacts-deployer.py --polarion-home <polarion_home> --polarion-version <version>
"""

NESTED_SECTION_RULE = '=' * 36


def write_pom_file_content(pom_file, group_id, artifact_id, version):
    pom_content_template = '''<?xml version="1.0" encoding="UTF-8"?>
        <project xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 https://maven.apache.org/xsd/maven-4.0.0.xsd" xmlns="http://maven.apache.org/POM/4.0.0"
            xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
            <modelVersion>4.0.0</modelVersion>
            <groupId>{group_id}</groupId>
            <artifactId>{artifact_id}</artifactId>
            <version>{version}</version>
            <description>POM was automatically created by polarion-artifact-deployer utility</description>
        </project>'''
    pom_content = textwrap.dedent(pom_content_template.format(**locals()))

    with open(pom_file, 'w') as output_file:
        output_file.write(pom_content)


def mvn_executable():
    # Resolved here because no shell looks it up any more; on Windows this finds mvn.cmd.
    mvn = shutil.which('mvn')
    if mvn is None:
        sys.exit('mvn not found on PATH')
    return mvn


def execute_mvn_command(mvn_action, file_name, group_id, artifact_id, version):
    separator()
    print(f'path       : {file_name}')
    print(f'groupId    : {group_id}')
    print(f'artifactId : {artifact_id}')
    print(f'version    : {version}')

    mvn_dependency_template = '''\
    <dependency>
        <groupId>{group_id}</groupId>
        <artifactId>{artifact_id}</artifactId>
        <version>{version}</version>
        <scope>provided</scope>
        <type>jar</type>
    </dependency>'''
    mvn_dependency = textwrap.dedent(mvn_dependency_template.format(group_id=group_id, artifact_id=artifact_id, version=version))

    missing = ['jar', 'pom']
    if mvn_action == 'deploy' and args.skip_existing:
        missing = missing_files(group_id, artifact_id, version)
        if not missing:
            print(f'{group_id}:{artifact_id}:{version} already exists in the repository, skipping it')
            return mvn_dependency

    # Looked up before the pom is written: when mvn is missing, the exit leaves no temporary file behind.
    mvn = mvn_executable()

    pom_file = tempfile.gettempdir() + os.sep + "pom.xml"
    # Decided before the pom is written: when a half done artifact stops the run, no temporary file stays behind.
    deployed_file, packaging = file_to_deploy(missing, file_name, pom_file)
    write_pom_file_content(pom_file, group_id, artifact_id, version)

    # An argument list without a shell: a path or a version with spaces or shell characters stays one argument.
    mvn_command = [mvn, f'{mvn_action}:{mvn_action}-file', f'-Dfile={deployed_file}', f'-DgroupId={group_id}',
                   f'-DartifactId={artifact_id}', f'-Dversion={version}', f'-Dpackaging={packaging}',
                   '-DgeneratePom=false', f'-DpomFile={pom_file}']

    if args.settings_path:
        mvn_command += ['--settings', args.settings_path]

    if args.repository_id:
        mvn_command.append(f'-DrepositoryId={args.repository_id}')

    if args.repository_url:
        mvn_command.append(f'-Durl={args.repository_url}')

    separator()
    print(' '.join(mvn_command))

    try:
        exit_code = subprocess.run(mvn_command, check=False).returncode
        if exit_code != 0:
            sys.exit(exit_code)
    finally:
        os.remove(pom_file)

    separator()
    print(mvn_dependency)
    separator()
    return mvn_dependency


def interpolate_env(value):
    # Maven resolves ${env.NAME} in settings.xml; an unclosed placeholder stays as it is.
    result = value
    search_from = 0
    while True:
        start = result.find('${env.', search_from)
        if start < 0:
            return result
        end = result.find('}', start)
        if end < 0:
            return result
        name = result[start + len('${env.'):end]
        result = result[:start] + os.environ.get(name, '') + result[end + 1:]
        search_from = start


# settings.xml does not change during a run, so it is read once.
_auth_headers_cache = None


def read_auth_headers():
    # The existence check authenticates like the deploy: the username and password, then the httpHeaders of the server.
    global _auth_headers_cache
    if _auth_headers_cache is not None:
        return _auth_headers_cache
    _auth_headers_cache = {}
    if not args.settings_path or not args.repository_id:
        return _auth_headers_cache
    try:
        root = ElementTree.parse(args.settings_path).getroot()
    except (OSError, ElementTree.ParseError):
        return _auth_headers_cache
    for server in root.iter():
        if local_name(server.tag) == 'server' and child_text(server, 'id') == args.repository_id:
            _auth_headers_cache = server_auth_headers(server)
            break
    return _auth_headers_cache


def server_auth_headers(server):
    headers = {}
    username = child_text(server, 'username')
    if username is not None:
        password = interpolate_env(child_text(server, 'password') or '')
        credentials = f'{interpolate_env(username)}:{password}'.encode()
        headers['Authorization'] = 'Basic ' + base64.b64encode(credentials).decode()
    for prop in server.iter():
        if local_name(prop.tag) == 'property':
            name = child_text(prop, 'name')
            value = child_text(prop, 'value')
            if name and value is not None:
                headers[name] = interpolate_env(value)
    return headers


def local_name(tag):
    return tag.rsplit('}', 1)[-1]


def child_text(element, name):
    return next(((child.text or '').strip() for child in element if local_name(child.tag) == name), None)


def file_to_deploy(missing, jar_file, pom_file):
    # A repository that forbids redeployment rejects a file it already has, but accepts the missing one.
    # deploy-file sends the jar before the pom, so an interrupted deploy can leave the jar without the pom:
    # that artifact gets the pom only. Returns the file to deploy and its packaging.
    if missing == ['pom']:
        print('the jar is already in the repository, deploying the pom only')
        return pom_file, 'pom'
    if missing == ['jar']:
        # deploy-file always sends a pom too, and the repository already has it.
        sys.exit(f'the repository has the pom of {jar_file} but not the jar: delete that version and run again')
    return jar_file, 'jar'


def resource_exists(url):
    # True or False when the repository answers, None when the check itself fails.
    request = urllib.request.Request(url, method='HEAD')
    for name, value in read_auth_headers().items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            return False
        print(f'could not check {url} (HTTP {error.code}), deploying it')
        return None
    except urllib.error.URLError as error:
        print(f'could not check {url} ({error}), deploying it')
        return None


def missing_files(group_id, artifact_id, version):
    # The extensions of the artifact files that the repository does not have yet, in deploy order.
    if not args.repository_url:
        return ['jar', 'pom']
    base = f"{args.repository_url.rstrip('/')}/{group_id.replace('.', '/')}/{artifact_id}/{version}/{artifact_id}-{version}"
    found = {extension: resource_exists(f'{base}.{extension}') for extension in ('jar', 'pom')}
    # Deploying again surfaces the real error, so a failed check never skips a file or stops the run.
    if None in found.values():
        return ['jar', 'pom']
    return [extension for extension, exists in found.items() if not exists]


def artifact_id_of(jar_name, lowercase=False):
    # A repository reads <artifactId>-SNAPSHOT/maven-metadata.xml as the metadata of a snapshot version
    # and rejects it in a release repository, so the suffix goes.
    artifact_id = jar_name.removesuffix('.jar').removesuffix('-SNAPSHOT')
    # GitHub Packages rejects an artifactId with uppercase letters (HTTP 422).
    return artifact_id.lower() if lowercase else artifact_id


def separator():
    print('-' * 20)


def process_bundles_folders(folder_names, version, jars_in_bundles_as_mvn_deps):
    for plugin_name in folder_names:
        print('handling ' + plugin_name + ' ...')
        plugin_name_tokens = plugin_name.split('_')
        group_id = plugin_name_tokens[0]
        process_jars_in_bundles_folders(plugin_name, group_id, version, jars_in_bundles_as_mvn_deps)


def process_jars_in_bundles_folders(plugin_name, group_id, version, jars_in_bundles_as_mvn_deps):
    polarion_plugin_path = polarion_plugins_path + os.sep + plugin_name
    used_artifact_ids = set()
    for entry_name in sorted(os.listdir(polarion_plugin_path)):
        if entry_name.endswith('.jar'):
            jar_path = polarion_plugin_path + os.sep + entry_name
            artifact_id = artifact_id_of(entry_name, args.lowercase_artifact_ids)
            if artifact_id in used_artifact_ids:
                print(f'skipping {jar_path}: {group_id}:{artifact_id} is already used by another jar of the bundle')
                continue
            used_artifact_ids.add(artifact_id)
            mvn_dep = execute_mvn_command(args.mvn_action, jar_path, group_id, artifact_id, version)
            jars_in_bundles_as_mvn_deps.append(mvn_dep)


def parse_manifest(text):
    # A manifest line wraps at 72 bytes; a line that starts with a space continues the previous one.
    unfolded = text.replace('\r\n', '\n').replace('\r', '\n').replace('\n ', '')
    headers = {}
    for line in unfolded.split('\n'):
        # A blank line ends the main section; the per-entry sections after it hold no bundle headers.
        if not line.strip():
            if headers:
                break
            continue
        name, colon, value = line.partition(':')
        if colon:
            # Header names are case-insensitive, so they are stored in lower case.
            headers[name.strip().lower()] = value.strip()
    return headers


def split_outside_quotes(value, separator):
    # A quoted value such as uses:="a,b" can contain the separator, and a backslash escapes a quote in it.
    parts = []
    current = ''
    quoted = False
    escaped = False
    for char in value:
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append(current)
            current = ''
            continue
        current += char
    parts.append(current)
    return parts


def header_clause_names(value):
    # A clause lists one or more names, then its attributes (a=b) and directives (a:=b).
    names = []
    for clause in split_outside_quotes(value, ','):
        for part in split_outside_quotes(clause, ';'):
            if len(split_outside_quotes(part, '=')) > 1:
                break
            name = part.strip().strip('"')
            if name:
                names.append(name)
    return names


def jar_packages(jar_path):
    with zipfile.ZipFile(jar_path) as jar:
        return {os.path.dirname(name).replace('/', '.') for name in jar.namelist()
                if name.endswith('.class') and not name.startswith('META-INF/')}


def exported_nested_jars(bundle_path):
    # A nested jar is visible to other bundles only when the bundle loads it and exports one of its packages.
    manifest_path = os.path.join(bundle_path, 'META-INF', 'MANIFEST.MF')
    if not os.path.isfile(manifest_path):
        return []
    with open(manifest_path, encoding='utf-8', errors='replace') as manifest_file:
        headers = parse_manifest(manifest_file.read())
    exported_packages = set(header_clause_names(headers.get('export-package', '')))
    selected = []
    for entry in header_clause_names(headers.get('bundle-classpath', '')):
        # Root jars have no slash; the bundle pass installs them already.
        if '/' not in entry or not entry.endswith('.jar'):
            continue
        relative_path = os.path.join(*entry.split('/'))
        jar_path = os.path.join(bundle_path, relative_path)
        if os.path.isfile(jar_path) and jar_packages(jar_path) & exported_packages:
            selected.append(relative_path)
    return selected


def process_nested_jars(folder_names, version, nested_jars_as_mvn_deps):
    for plugin_name in folder_names:
        group_id = plugin_name.split('_')[0]
        bundle_path = polarion_plugins_path + os.sep + plugin_name
        # Equal coordinates map to one repository file, so a second jar would replace the first one.
        used_artifact_ids = {artifact_id_of(name, args.lowercase_artifact_ids) for name in os.listdir(bundle_path) if name.endswith('.jar')}
        for relative_path in exported_nested_jars(bundle_path):
            artifact_id = artifact_id_of(os.path.basename(relative_path), args.lowercase_artifact_ids)
            jar_path = bundle_path + os.sep + relative_path
            if artifact_id in used_artifact_ids:
                print(f'skipping {jar_path}: {group_id}:{artifact_id} is already used by another jar of the bundle')
                continue
            used_artifact_ids.add(artifact_id)
            mvn_dep = execute_mvn_command(args.mvn_action, jar_path, group_id, artifact_id, version)
            nested_jars_as_mvn_deps.append(mvn_dep)


def process_bundles_jars(jar_names, version, bundles_as_mvn_deps):
    used_artifact_ids = set()
    for jar_name in jar_names:
        artifact_id = artifact_id_of(jar_name, args.lowercase_artifact_ids)
        jar_path = polarion_plugins_path + os.sep + jar_name
        if artifact_id in used_artifact_ids:
            print(f'skipping {jar_path}: com.polarion.thirdparty:{artifact_id} is already used by another jar')
            continue
        used_artifact_ids.add(artifact_id)
        mvn_dep = execute_mvn_command(args.mvn_action, jar_path, 'com.polarion.thirdparty', artifact_id, version)
        bundles_as_mvn_deps.append(mvn_dep)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='install or deploy Polarion artifacts to maven repository')
    parser.add_argument('--polarion-home', metavar='path', required=True, dest='polarion_home', action='store', help='Polarion installation folder')
    parser.add_argument('--polarion-version', metavar='version', required=True, dest='polarion_version', action='store', help='Polarion version')
    parser.add_argument('--action', dest='mvn_action', action='store', choices={'install', 'deploy'}, default='install', help='maven action')
    parser.add_argument('--settings-path', metavar='path', dest='settings_path', help='path to settings.xml')
    parser.add_argument('--repository-id', metavar='repo', dest='repository_id', action='store', help='repository id from maven settings.xml')
    parser.add_argument('--repository-url', metavar='url', dest='repository_url', action='store', help='repository URL to deploy the artifacts')
    parser.add_argument('--skip-existing', dest='skip_existing', action='store_true',
                        help='on deploy, skip an artifact whose jar and pom are already in the repository')
    parser.add_argument('--lowercase-artifact-ids', dest='lowercase_artifact_ids', action='store_true',
                        help='write every artifactId in lowercase, for a repository such as GitHub Packages')

    args = parser.parse_args()

    # The version becomes a Maven coordinate and a mvn argument, so accept only the characters a version uses.
    if not re.fullmatch(r'[0-9A-Za-z][0-9A-Za-z._-]*', args.polarion_version):
        parser.error(f'invalid Polarion version: {args.polarion_version!r}')

    print('polarion home = ' + args.polarion_home)
    print('polarion version = ' + args.polarion_version)
    polarion_plugins_path = args.polarion_home + os.sep + 'polarion' + os.sep + 'plugins'
    print('polarion plugins path = ' + polarion_plugins_path)
    print('mvn action = ' + args.mvn_action)

    plugins_bundles = []
    polarion_jars = []

    for root, folders, files in os.walk(polarion_plugins_path):
        for folder in folders:
            plugins_bundles.append(folder)
        for file in files:
            if file.endswith('.jar'):
                polarion_jars.append(file)
        break

    print('following polarion bundles detected = ', plugins_bundles)
    print()
    print('following polarion jars detected = ', polarion_jars)
    print()

    bundles_mvn_deps = []
    jars_in_bundles_mvn_deps = []
    nested_jars_mvn_deps = []

    process_bundles_folders(plugins_bundles, args.polarion_version, jars_in_bundles_mvn_deps)
    process_nested_jars(plugins_bundles, args.polarion_version, nested_jars_mvn_deps)
    process_bundles_jars(polarion_jars, args.polarion_version, bundles_mvn_deps)
    print('####################################')
    print('Runtime platform maven dependencies:')
    print('####################################')
    print(os.linesep.join(bundles_mvn_deps))
    print('####################################')

    print('************************************')
    print('Compile platform maven dependencies:')
    print('************************************')
    print(os.linesep.join(jars_in_bundles_mvn_deps))
    print('************************************')

    print(NESTED_SECTION_RULE)
    print('Nested bundle dependencies:')
    print(NESTED_SECTION_RULE)
    print(os.linesep.join(nested_jars_mvn_deps))
    print(NESTED_SECTION_RULE)
