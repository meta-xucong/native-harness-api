"""Initialize generated Native configs and check the read-only HTTP preflight."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import sqlite3
import tempfile
import unittest
from urllib.parse import urlsplit
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from prepare_native_deployment import build_plan
from public_harness_preflight import check
from native_harness_api.runtime import RuntimeConfig
from native_harness_api.bridge_client import NodeClient
from native_harness_api.ledger_http import LedgerHTTP
from native_harness_api.ledger_runtime import LedgerRuntimeConfig, main as ledger_main
from native_harness_api.ledger_store import NativeLedger
from test_native_ledger_http import http_server

class DeploymentPlanHTTPTests(unittest.TestCase):
 def test_generated_server_config_and_preflight(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory)
   spec={'bridge_origin':'https://node.example.com','user_id':7,'api_key_id':9,'model_alias':'workbuddy-fixture','native_model':'fixture-model','windows_bundle_root':'C:/Client','windows_profile_root':'C:/Profile','bridge_data_dir':'/var/lib/native-test'}
   plan=build_plan(spec)
   ledger=plan['native-ledger.json']
   self.assertEqual(ledger['database'],'/var/lib/native-test/ledger.sqlite')
   self.assertEqual(plan['facade.json']['bridge_url'],f"https://localhost:{ledger['port']}")
   self.assertEqual(plan['windows-node.json']['bridge_url'],spec['bridge_origin'])
   cert,key=root/'unused.crt',root/'unused.key';cert.touch();key.touch()
   # The CLI checks path presence. This fixture exercises the HTTP handlers on a
   # local socket without a TLS certificate or configured public origin.
   ledger.update(database=str(root/'ledger.sqlite'),tls_certfile=str(cert),tls_keyfile=str(key))
   for name,value in plan.items():(root/name).write_text(json.dumps(value))
   args=['--config',str(root/'native-ledger.json'),'--initialize']
   ledger_main(args)
   with self.assertRaises(FileExistsError):ledger_main(args)
   config=LedgerRuntimeConfig.load(root/'native-ledger.json')
   app=LedgerHTTP(NativeLedger(config.database,config.harness),'s'*32,'n'*32)
   env={'NATIVE_BRIDGE_SOURCE_TOKEN':'s'*32,'NATIVE_FACADE_TOKEN':'f'*32}
   with http_server(app) as url:
    # Only transport origin is changed for this loopback fixture; all generated
    # identities, owner and model contracts remain byte-for-byte unchanged.
    config=replace(RuntimeConfig.load(root/'facade.json'),bridge_url=url)
    with http_server(config.facade(env)) as facade_url:
     config=replace(config,port=urlsplit(facade_url).port)
     result=check(config,env)
     self.assertTrue(result['bridge_contract']);self.assertTrue(result['facade_auth'])
     self.assertFalse(result['inference_started']);self.assertFalse(result['native_account_verified'])
     self.assertIsNone(NodeClient(url,'n'*32).next_task())
   with closing(sqlite3.connect(root/'ledger.sqlite')) as con:
    self.assertEqual(con.execute('select count(*) from tasks').fetchone()[0],0)
