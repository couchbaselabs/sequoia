import requests
import dns.resolver

import argparse
import subprocess
import logging
import time
import random
from string import ascii_letters, digits
import concurrent.futures
from typing import List, Dict

class MagmaLoader:
    def __init__(self):
        self.host = None
        self.username = None
        self.password = None
        self.host = None
        self.srv = None
        self.count = 1
        self.bucket_name = None
        self.scope = None
        self.collection = None
        self.start = 0
        self.end = None
        self.percent_create = 50
        self.percent_update = 30
        self.percent_delete = 20
        self.key_prefix = "doc"
        self.ops_rate = None
        self.mutations_timeout = None
        self.value_type = "Hotel"
        self.model = None
        self.base64 = False
        self.workers = 1
        self.doc_size = 1024
        self.all_coll = False
        self.tls = False
        self.port = 8091
        self.indexer_port = 9102
        self.protocol = "http"
        self.skip_default = False
        self.scope_filter = []
        self.collection_filter = []
        self.parallel = 10
        self.doc_template = "Hotel"
        self.mutations_mode = False
        self.delete_mode = False
        self.mutate = 0
        self.sift_reload = False
        self.expiry_mode = False
        self.expiry_percentage = 0
        self.expiry_duration = 0
        self.sift_path = None
        self.vec_file_path = None
        self.sift_file_path = None
        self.msmarco_mode = False
        self.log = logging.getLogger("magmaloader")

    def run(self):
        usage = '''%prog -n hostname(connection string) -u username -p password -b bucket -s scope_name -c collection_name
                    -pc percentage_create -pc percentage_delete -pu percentage_update -pd percentage_delete -kp key_prefix
                    --start start_num --end end_num --srv True/False --ops_rate ops_rate --all_coll True/False
                    --scopes scope_names --collections collection_names --parallel loaders_at_once
                '''
        parser = argparse.ArgumentParser()
        parser.add_argument("--host", dest="host", help="connection string/server IP")
        parser.add_argument("--user", dest="username", default="Administrator", help="user name default=Administrator")
        parser.add_argument("--password", dest="password", default="password", help="password default=password")
        parser.add_argument("--bucket", dest="bucket", default="default", help="bucket, default=default")
        parser.add_argument("--scope", dest="scope", help="scope name")
        parser.add_argument("--collection", dest="collection", help="collection name")
        parser.add_argument("--start", dest="start", help="start sequence number")
        parser.add_argument("--end", dest="end", help="end sequence number")
        parser.add_argument("--pc", dest="percentage_create", help="Percentage of create mutations", default=50)
        parser.add_argument("--pu", dest="percentage_update", help="Percentage of update mutations", default=30)
        parser.add_argument("--pd", dest="percentage_delete", help="Percentage of delete mutations", default=20)
        parser.add_argument("--ops_rate", dest="ops_rate", help="Rate of mutations")
        parser.add_argument("--model", dest="model", default= "sentence-transformers/all-MiniLM-L6-v2",
                            help="Vector embedding generation model")
        parser.add_argument("--base64", dest="base64", default="false",
                            help="Used Base64 encodings for Vector embeddings")
        parser.add_argument("--all_coll", dest="all_coll", help="True if data to be loaded on all collections", default="false")
        parser.add_argument("--srv", dest="srv", help="Set to true if host is SRV", default="false")
        parser.add_argument("--tls", dest="tls", help="Set to true if host is SRV", default="false")
        parser.add_argument("--scopes", dest="scopes", default=None,
                            help="Comma separated scope names (e.g. 'scope-00,scope-10'). Loads every collection of these scopes, "
                                 "read from the bucket like --all_coll. Combine with --collections to narrow it. "
                                 "Each scope must exist in the bucket")
        parser.add_argument("--collections", dest="collections", default=None,
                            help="Comma separated collection names (e.g. 'coll-00,coll-05'). Loads these collections of every "
                                 "scope (or of the --scopes ones), read from the bucket like --all_coll. "
                                 "Each collection must exist in at least one of those scopes")
        parser.add_argument("--parallel", dest="parallel", default=10, type=int,
                            help="How many collections are loaded at once (one Java loader each), default=10")
        parser.add_argument("--skip_default", dest="skip_default", help="True if dataload needs to be skipped on default collection",
                            default="false")
        parser.add_argument("--sift_path", dest="sift_path", help="dataset path", default=None)
        parser.add_argument("--rr", dest="rr", help='Incremental data loading until indexer hits a specific resident ratio')
        parser.add_argument("--bucket_list", dest="bucket_list", help='A list of buckets passed in a comma seperated manner for data loading till a rr')
        parser.add_argument("--doc_template", dest="doc_template", help="doc template to be used for loader", default="Hotel")
        parser.add_argument("--mutations_mode", dest="mutations_mode", help="running magmaloader in continuous mutations mode",
                            default="false")
        parser.add_argument("--delete_mode", dest="delete_mode", default="false",
                            help="One pass that deletes the keys --start..--end (end exclusive) and exits. Unlike --mutations_mode, "
                                 "which keeps mutating until --mutations_timeout")
        parser.add_argument("--mutate", dest="mutate", help="mutation count",
                            default=0)
        parser.add_argument("--sift_reload", dest="sift_reload", default="false",
                            help="With --sift_path: upsert the exact SIFT docs of --start..--end (restores deleted docs, rewrites "
                                 "existing ones identically). Unlike --mutations_mode, which shifts the vectors (-mutate 5)")
        parser.add_argument("--expiry_mode", dest="expiry_mode", help="running magmaloader with expiry workload",
                            default="false")
        parser.add_argument("--percentage_expiry", dest="percentage_expiry", help="percentage of documents to be expired",
                            default=0, type=int)
        parser.add_argument("--max_ttl", dest="max_ttl", help="max ttl for the documents",
                            default=1800, type=int)
        parser.add_argument("--mutations_timeout", dest="mutations_timeout", help="mutations timeout period in seconds",
                            default=3600)
        parser.add_argument("--num_workers", dest="num_workers", help="True if dataload needs to be skipped on default collection", default=10)
        parser.add_argument("--key_prefix", dest="key_prefix", help="Key prefix for loaded documents", default="doc")
        parser.add_argument("--vec_file_path", dest="vec_file_path", help="Path to sparse vector file for MSMARCO loader (e.g. /data/sparse/collection.vecs)", default=None)
        parser.add_argument("--sift_file_path", dest="sift_file_path", help="Path to SIFT dense vector file for MSMARCO loader (e.g. /data/bigann/bigann_base.bvecs)", default=None)
        parser.add_argument("--msmarco_mode", dest="msmarco_mode", help="Set to true to use MSMARCO loader (requires --vec_file_path)", default="false")
        args = parser.parse_args()
        self.host = args.host
        self.username = args.username
        self.password = args.password
        # self.list=options.list.split(",")
        self.tls = True if args.tls.lower() == 'true' else False
        self.ops_rate = args.ops_rate
        self.srv = True if args.srv.lower() == 'true' else False
        self.base64 = True if args.base64.lower() == 'true' else False
        self.percent_delete = args.percentage_delete
        self.percent_update = args.percentage_update
        self.percent_create = args.percentage_create
        self.expiry_percentage = args.percentage_expiry
        self.expiry_duration = args.max_ttl
        self.start = args.start
        self.end = args.end
        self.scope = args.scope
        self.collection = args.collection
        self.bucket_name = args.bucket
        self.model = args.model
        self.mutations_mode = args.mutations_mode.lower() == 'true'
        self.delete_mode = args.delete_mode.lower() == 'true'
        self.mutate = int(args.mutate)
        self.sift_reload = args.sift_reload.lower() == 'true'
        self.expiry_mode = args.expiry_mode.lower() == 'true'
        self.mutations_timeout = int(args.mutations_timeout)
        self.sift_path = args.sift_path
        self.vec_file_path = args.vec_file_path
        self.sift_file_path = args.sift_file_path
        self.msmarco_mode = True if args.msmarco_mode.lower() == 'true' else False
        if args.rr is None:
            self.rr = None
        else:
            self.rr = int(args.rr)
            self.bucket_list = args.bucket_list.split(",")
        self.doc_template = args.doc_template
        self.workers = int(args.num_workers)
        self.key_prefix = args.key_prefix
        self.all_coll = True if args.all_coll.lower() == 'true' else False
        self.skip_default = True if args.skip_default.lower() == 'true' else False
        self.scope_filter = self.split_filter(args.scopes)
        self.collection_filter = self.split_filter(args.collections)
        self.parallel = args.parallel
        if self.parallel < 1:
            self.log.error("--parallel must be at least 1")
            exit(1)
        self.ops_rate = 40000 if not args.ops_rate else int(args.ops_rate)
        if self.tls:
            self.port = 18091
            self.protocol = "https"
        if self.host is None:
            self.log.info("Hostname is mandatory")
            parser.print_help()
            exit(1)
        if self.delete_mode and (self.sift_path or (self.msmarco_mode and self.vec_file_path)):
            # the SIFT and MS MARCO loaders run first and would load these keys instead of deleting them
            self.log.error("--delete_mode only works with the regular loader: drop --sift_path / --msmarco_mode")
            exit(1)
        if self.rr is None:
            if (self.msmarco_mode and self.vec_file_path) or self.sift_path:
                # The SIFT and MS MARCO loaders make one pass over start..end. With --mutations_mode they keep
                # making passes until --mutations_timeout, each pass with the next vector offset (-mutate) so
                # every pass really changes the vectors.
                loader = self.load_msmarco_data if (self.msmarco_mode and self.vec_file_path) else self.load_sift_data
                start_time, mutation_pass = time.time(), 0
                while True:
                    mutation_pass += 1
                    loader(bucket_name=self.bucket_name, mutations_mode=self.mutations_mode,
                           mutation_pass=mutation_pass)
                    if not self.mutations_mode or self.sift_reload:
                        break
                    if time.time() - start_time >= self.mutations_timeout:
                        self.log.info(f"Mutations timeout of {self.mutations_timeout} seconds reached "
                                      f"after {mutation_pass} pass(es)")
                        break
            else:
                start_time = time.time()
                while True:
                    self.load_data(bucket_name=self.bucket_name, random_key_prefix=False)
                    if not self.mutations_mode or self.mutate > 0 or self.delete_mode: # No mutation, single mutation or one-shot delete
                        break
                    if time.time() - start_time >= self.mutations_timeout: # continuous mutations
                        self.log.info(f"Mutations timeout of {self.mutations_timeout} seconds reached")
                        break
        else:
            self.load_data_till_rr()

    @staticmethod
    def split_filter(value):
        """Turns 'a, b,' into ['a', 'b']; None or '' gives []"""
        if not value:
            return []
        return [item.strip() for item in value.split(",") if item.strip()]

    def get_target_collections(self, bucket_name):
        """
        The collections to load, as {scope: [collection, ...]}.
        --all_coll, --scopes or --collections read the bucket's collections and keep the named ones;
        otherwise it is the one --scope/--collection pair. Scopes and collections are sorted by name, so two
        runs with the same arguments load the same collections in the same order.
        """
        if not (self.all_coll or self.scope_filter or self.collection_filter):
            if not self.scope or not self.collection:
                raise ValueError("Scope and collection must be provided when not using --all_coll, --scopes or --collections")
            return {self.scope: [self.collection]}
        bucket_colls = self.get_all_collections(bucket_name)
        # A name that is not in the bucket is an error: loading less than asked for must not pass quietly.
        missing_scopes = [scope for scope in self.scope_filter if scope not in bucket_colls]
        if missing_scopes:
            raise ValueError(f"--scopes: bucket {bucket_name} has no scope {', '.join(missing_scopes)}")
        scope_coll_map = {}
        for scope, coll_list in sorted(bucket_colls.items()):
            if self.scope_filter and scope not in self.scope_filter:
                continue
            colls = sorted(coll for coll in coll_list
                           if not self.collection_filter or coll in self.collection_filter)
            if colls:
                scope_coll_map[scope] = colls
        found = {coll for colls in scope_coll_map.values() for coll in colls}
        missing_colls = [coll for coll in self.collection_filter if coll not in found]
        if missing_colls:
            raise ValueError(f"--collections: no selected scope of bucket {bucket_name} has collection "
                             f"{', '.join(missing_colls)}")
        total = len([coll for colls in scope_coll_map.values() for coll in colls])
        if total == 0:
            raise ValueError(f"No collection of bucket {bucket_name} to load")
        self.log.info(f"Loading {total} collections in {len(scope_coll_map)} scopes of bucket {bucket_name}")
        return scope_coll_map

    def get_all_collections(self, bucket_name):
        if self.srv:
            host = self.fetch_rest_url(self.host)
        else:
            host = self.host
        url = f"{self.protocol}://{host}:{self.port}/pools/default/buckets/{bucket_name}/scopes"
        print(f"Url is {url}")
        response = requests.get(url, verify=False, auth=(self.username, self.password))
        resp_json = response.json()
        scope_coll_map = {}
        for item in resp_json['scopes']:
            if item['name'] not in ['_system']:
                scope = item['name']
                coll_list = [item2['name'] for item2 in item['collections']]
                scope_coll_map[scope] = coll_list
        return scope_coll_map

    def get_indexer_stats(self,node):
        url = f"{self.protocol}://{node}:{self.indexer_port}/stats"
        response = requests.get(url, verify=False, auth=(self.username, self.password))
        json_parsed = response.json()
        index_map = {}
        for key in list(json_parsed.keys()):
            tokens = key.split(":")
            val = json_parsed[key]
            if len(tokens) == 1:
                field = tokens[0]
                index_map[field] = val
            if len(tokens) == 3:
                if tokens[0] not in index_map:
                    index_map[tokens[0]] = dict()
                if tokens[1] not in index_map[tokens[0]]:
                    index_map[tokens[0]][tokens[1]] = dict()
                index_map[tokens[0]][tokens[1]][tokens[2]] = val
        return index_map

    def fetch_rest_url(self, url):
        """
        returns the hostname for the srv domain
        """
        srv_info = {}
        srv_records = dns.resolver.resolve('_couchbases._tcp.' + url, 'SRV')
        for srv in srv_records:
            srv_info['host'] = str(srv.target).rstrip('.')
            srv_info['port'] = srv.port
        return srv_info['host']

    def rr_reached(self):
        index_nodes = self.get_nodes_from_service_map()
        index_rr = []
        for node in index_nodes:
            index_rr.append(int(self.get_indexer_stats(node)['avg_resident_percent']))
        self.log.info(f"Current Resident Ratios of Index nodes - {index_rr}")
        value = any(self.rr >= x for x in index_rr)
        return value

    def load_data_till_rr(self):
        while not self.rr_reached():
            for bucket in self.bucket_list:
                self.load_data(random_key_prefix=True,bucket_name=bucket)
            time.sleep(60)
            self.log.info("Giving some time to Resident Ratio to settle down")


    def get_nodes_from_service_map(self, service='index', all_nodes=True):
        service_nodes = []
        url = f"{self.protocol}://{self.host}:{self.port}/pools/default"
        self.log.info(f"url is {url}")
        response = requests.get(url, verify=False, auth=(self.username, self.password))
        resp_json = response.json()
        for node in resp_json['nodes']:
            if service in node["services"]:
                service_nodes.append(node["otpNode"].split('@')[1])
        try:
            if not all_nodes:
                return service_nodes[0]
            else:
                return service_nodes
        except:
            raise Exception("service node list is empty")

    def run_command(self, command: str) -> None:
        """Execute a single command and handle its output"""
        print(f"Running command: {command}")
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
        stdout, stderr = proc.communicate()
        if proc.returncode != 0:
            error_msg = f"Command failed with return code {proc.returncode}\n"
            error_msg += f"STDOUT: {stdout.decode('utf-8', errors='ignore')}\n"
            error_msg += f"STDERR: {stderr.decode('utf-8', errors='ignore')}"
            raise Exception(f"Exception in magma loader: {error_msg}")
        else:
            print(f"Command completed successfully: {stdout.decode('utf-8', errors='ignore')}")
    

    def get_expiry_range(self):
        """
        Calculate the range of documents that should have expiry set.
        For example, if start=0, end=1000, and expiry_percentage=25,
        returns (751, 1000) to indicate the last 25% of documents should expire.
        
        Returns: tuple (expiry_start, expiry_end)
        """
        start = int(self.start) if self.start is not None else 0
        end = int(self.end) if self.end is not None else 1000000
        
        total_range = end - start
        expiry_size = int(total_range * (self.expiry_percentage / 100))
        
        expiry_start = end - expiry_size
        expiry_end = end
        
        return expiry_start, expiry_end

    def get_commands(self, scope_coll_map: Dict[str, List[str]], random_key_prefix: bool = False) -> List[str]:
        """Generate all commands to be executed"""
        commands = []
        for scope in scope_coll_map:
            if scope == '_system':
                continue
            coll_list = scope_coll_map[scope]
            for coll in coll_list:
                if coll == '_default' and self.skip_default:
                    continue
                
                if self.delete_mode:
                    command = f"java -Xmx512m -jar magmadocloader.jar -n {self.host} " \
                            f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                            f"-p 11207 -create_s 0 -create_e 0 -update_s 0 -update_e 0 " \
                            f"-delete_s {self.start} -delete_e {self.end} -cr 0 -up 0 -dl 100" \
                            f" -docSize {self.doc_size} -keyPrefix {self.key_prefix} " \
                            f"-scope {scope} -collection {coll} " \
                            f"-workers {self.workers} -ops {self.ops_rate} -valueType {self.doc_template} "\
                            f"-model {self.model} -base64 {self.base64}"
                elif not self.mutations_mode:
                    if self.expiry_mode:
                        ep = self.expiry_percentage
                        cr = 100 - ep
                        expiry_s, expiry_e = self.get_expiry_range()
                        command = f"java -Xmx512m -jar magmadocloader.jar -n {self.host} " \
                            f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                            f"-p 11207 -create_s {self.start} -create_e {self.end} -expiry_s {expiry_s} -expiry_e {expiry_e} " \
                            f"-cr {cr} -up 0 -rd 0 -ex {ep} " \
                            f" -docSize {self.doc_size} -keyPrefix {self.key_prefix} " \
                            f"-scope {scope} -collection {coll} " \
                            f"-workers {self.workers} -maxTTL {self.expiry_duration} -ops {self.ops_rate} -valueType {self.doc_template} "\
                            f"-model {self.model} -base64 {self.base64}"
                    else:
                        command = f"java -Xmx512m -jar magmadocloader.jar -n {self.host} " \
                            f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                            f"-p 11207 -create_s {self.start} -create_e {self.end} " \
                            f"-cr 100 -up 0 -rd 0" \
                            f" -docSize {self.doc_size} -keyPrefix {self.key_prefix} " \
                            f"-scope {scope} -collection {coll} " \
                            f"-workers {self.workers} -ops {self.ops_rate} -valueType {self.doc_template} "\
                            f"-model {self.model} -base64 {self.base64}"
                else:
                    if self.mutate > 0:
                        update_s, update_e, create_s, create_e, delete_s, delete_e = self.start, self.end, 0, 0, 0, 0
                    else:
                        create_s, create_e, update_s, update_e, delete_s, delete_e = self.get_mutations_range()
                    cr = self.percent_create
                    up = self.percent_update
                    dl = self.percent_delete
                    command = f"java -Xmx512m -jar magmadocloader.jar -n {self.host} " \
                            f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                            f"-p 11207 -create_s {create_s} -create_e {create_e} -update_s {update_s} -update_e {update_e} -delete_s {delete_s} -delete_e {delete_e} " \
                            f"-cr {cr} -up {up} -dl {dl}" \
                            f" -docSize {self.doc_size} -keyPrefix {self.key_prefix} " \
                            f"-scope {scope} -collection {coll} " \
                            f"-workers {self.workers} -ops {self.ops_rate} -valueType {self.doc_template} " \
                            f"-model {self.model} -base64 {self.base64} -mutate {self.mutate}"
                commands.append(command)
        return commands

    def load_data(self, random_key_prefix=False, bucket_name="default"):
        self.bucket_name = bucket_name
        if random_key_prefix:
            self.key_prefix = ''.join(random.choices(ascii_letters + digits, k=10))

        scope_coll_map = self.get_target_collections(self.bucket_name)

        commands = self.get_commands(scope_coll_map, random_key_prefix)

        self.log.info(f"Generated {len(commands)} commands to execute")
        for i, cmd in enumerate(commands):
            self.log.info(f"Command {i+1}: {cmd}")

        # Execute commands in parallel using a ThreadPoolExecutor, --parallel at a time
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.parallel) as executor:
            futures = [executor.submit(self.run_command, cmd) for cmd in commands]

            # Use as_completed to handle exceptions immediately
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()  # This will raise any exception that occurred
                except Exception as e:
                    self.log.error(f"Command execution failed: {e}")
                    raise e

    def load_sift_data(self, random_key_prefix=False, bucket_name="default", mutations_mode=False, mutation_pass=1):
        self.bucket_name = bucket_name
        if random_key_prefix:
            self.key_prefix = ''.join(random.choices(ascii_letters + digits, k=10))
        scope_coll_map = self.get_target_collections(self.bucket_name)
        for scope in scope_coll_map:
            if scope == '_system':
                continue
            coll_list = scope_coll_map[scope]
            for coll in coll_list:
                if coll == '_default' and self.skip_default:
                    continue
                if self.sift_reload:
                    # DocLoader inserts on the create path (a key that exists is a failure) and upserts on the update
                    # path, so a reload goes through the update path: the doc of every id in start..end is written
                    # again with its own vector (-mutate 0: no vector offset) and the fields of its id range.
                    command = f"java -cp magmadocloader.jar SIFTLoader -n {self.host} " \
                          f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                          f"-create_s 0 -create_e 0 -update_s {self.start} -update_e {self.end} -cr 0 -up 100 -dl 0 " \
                          f"-scope {scope} -collection {coll} -p 11207 " \
                          f"-workers {self.workers} -ops {self.ops_rate} -valueType siftBigANN " \
                          f"-baseVectorsFilePath {self.sift_path} -mutate 0"
                elif not mutations_mode:
                    command = f"java -cp magmadocloader.jar SIFTLoader -n {self.host} " \
                          f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                          f"-create_s {self.start} -keyType Sequential -create_e {self.end} -cr 100 " \
                          f"-scope {scope} -collection {coll} -p 11207 " \
                          f"-workers {self.workers} -ops {self.ops_rate} -valueType siftBigANN "\
                          f"-baseVectorsFilePath {self.sift_path}"
                else:
                    command = f"java -cp magmadocloader.jar SIFTLoader -n {self.host} " \
                          f"-user '{self.username}' -pwd '{self.password}' -b {self.bucket_name} " \
                          f"-create_s 0 -create_e 0 -update_s {self.start} -update_e {self.end} -cr 0 -up 100 -dl 0 " \
                          f"-scope {scope} -collection {coll} -p 11207 " \
                          f"-workers 1 -ops {self.ops_rate} -valueType siftBigANN "\
                          f"-baseVectorsFilePath {self.sift_path} -mutate {4 + mutation_pass}"
                self.log.info("Will run this {}".format(command))
                proc = subprocess.Popen(command, stdout=subprocess.PIPE, shell=True)
                out = proc.communicate()
                if proc.returncode != 0:
                    raise Exception("Exception in magma loader to {}".format(out))

    def load_msmarco_data(self, random_key_prefix=False, bucket_name="default", mutations_mode=False, mutation_pass=1):
        """
        Load MSMARCO documents with sparse and/or dense (SIFT) embeddings via
        the MSMARCOLoader Java class. Uses two different classpaths:
          - Insert: ../DocLoader-1.0-jar-with-dependencies.jar
          - Mutate: ../classes:lib/*

        When both --vec_file_path and --sift_file_path are provided, uses
        MSMARCOSiftEmbeddingProduct valueType; when only --vec_file_path is
        provided, emits sparse-only commands (no valueType, no siftFilePath).
        """
        self.bucket_name = bucket_name
        if random_key_prefix:
            self.key_prefix = ''.join(random.choices(ascii_letters + digits, k=10))
        scope_coll_map = self.get_target_collections(self.bucket_name)

        has_dense = self.sift_file_path is not None

        for scope in scope_coll_map:
            if scope == '_system':
                continue
            coll_list = scope_coll_map[scope]
            for coll in coll_list:
                if coll == '_default' and self.skip_default:
                    continue

                if not mutations_mode:
                    classpath = "../classes:lib/*"
                    ops_flag = f"-cr 100 -create_s {self.start} -create_e {self.end}"
                else:
                    classpath = "../classes:lib/*"
                    ops_flag = f"-up 100 -update_s {self.start} -update_e {self.end} -mutate {self.mutate + mutation_pass}"

                # SharedClusterManager enables the TLS SDK environment only when
                # the memcached port is 11207; use it so --tls true reaches Capella.
                kv_port = "11207" if self.tls else "11210"
                command = f"java -cp {classpath} MSMARCOLoader " \
                    f"-n {self.host} " \
                    f"-user '{self.username}' -pwd '{self.password}' " \
                    f"-b {self.bucket_name} -p {kv_port} " \
                    f"-scope {scope} -collection {coll} " \
                    f"{ops_flag} " \
                    f"-w {self.workers} -ops {self.ops_rate} " \
                    f"-keyPrefix {self.key_prefix} " \
                    f"-vecFilePath {self.vec_file_path} "

                if has_dense:
                    command += f"-valueType MSMARCOSiftEmbeddingProduct " \
                        f"-siftFilePath {self.sift_file_path}"
                    if self.base64:
                        # --base64 true: the dense and sparse vectors are written base64-encoded (DocLoader Product2)
                        command += " -base64 true"

                self.log.info("Will run this {}".format(command))
                proc = subprocess.Popen(command, stdout=subprocess.PIPE, shell=True)
                out = proc.communicate()
                if proc.returncode != 0:
                    raise Exception("Exception in MSMARCO loader: {}".format(out))

    def get_mutations_range(self):
        """
        Calculate mutation ranges for create, update, and delete operations based on percentages.
        Returns: (create_s, create_e, update_s, update_e, delete_s, delete_e)
        
        - Creates always get full range (they can create anywhere)
        - Updates and deletes get non-overlapping sub-ranges based on their percentages
        """
        start = int(self.start) if self.start is not None else 0
        end = int(self.end) if self.end is not None else 1000000

        total_range = end - start
        
        create_pct = int(self.percent_create)
        update_pct = int(self.percent_update)
        delete_pct = int(self.percent_delete)
        
        # Creates: full range if percentage > 0, else no range
        if create_pct > 0:
            create_s = start
            create_e = end
        else:
            create_s = 0
            create_e = 0
        
        # Updates and Deletes: allocate non-overlapping ranges
        current_pos = start
        
        if update_pct > 0:
            update_size = int(total_range * (update_pct / 100.0))
            update_s = current_pos
            update_e = current_pos + update_size
            current_pos = update_e  # Next range starts after update
        else:
            update_s = 0
            update_e = 0
        
        if delete_pct > 0:
            delete_size = int(total_range * (delete_pct / 100.0))
            delete_s = current_pos
            delete_e = current_pos + delete_size
            # Special case: if only deletes (100%), use full range
            if delete_pct == 100 and create_pct == 0 and update_pct == 0:
                delete_s = start
                delete_e = end
        else:
            delete_s = 0
            delete_e = 0

        return create_s, create_e, update_s, update_e, delete_s, delete_e

if __name__ == '__main__':
    docloader = MagmaLoader()
    docloader.run()
