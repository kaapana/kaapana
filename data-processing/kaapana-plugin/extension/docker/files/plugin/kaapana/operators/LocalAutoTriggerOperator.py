# !!! DEPRECATION WARNING: Local Operators are deprecated and will be replaced with operators that run in Kubernetes pods in the next release v0.7.0.
# If you have a custom Local Operator, it should be migrated to a processing container based operator.
import copy
import hashlib
import json
import os
import random
import shutil
import time
from glob import glob
from os.path import exists, join
from re import search, sub

import pydicom
import requests
from airflow.api.common.trigger_dag import trigger_dag as trigger
from airflow.exceptions import AirflowException, DagNotFound, DagRunAlreadyExists
from airflow.models import DagBag, DagRun
from kaapana.blueprints.kaapana_global_variables import SERVICES_NAMESPACE
from kaapana.blueprints.kaapana_utils import generate_run_id
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator
from sqlalchemy.exc import IntegrityError

TRIGGER_RULE_FILES = "/kaapana/mounted/workflows/**/*trigger_rule.json"
TRIGGER_ATTEMPTS = 10


# Define a function to convert a string to camel case
def camel_case(s: str):
    # Use regular expression substitution to replace underscores and hyphens with spaces,
    # then title case the string (capitalize the first letter of each word), and remove spaces
    s = sub(r"(_|-)+", " ", s).title().replace(" ", "")

    # Join the string, ensuring the first letter is lowercase
    return "".join([s[0].lower(), s[1:]])


# ignore the service prefix while retriving dag settings
# from the backend
def ignore_service_prefix(dagname: str):
    return dagname.replace("service-", "")


class LocalAutoTriggerOperator(KaapanaPythonBaseOperator):
    """
    Operator to trigger workflows from within a workflow.
    To automatically trigger workflows configuration JSON files with the name */*trigger_rule.json* are needed.
    The operator search for all files with this extension in the dags folder.

    **Inputs:**

    JSON file example:

    .. code-block:: python

        [{
            "search_tags": {
                "0x0008,0x0060": "SEG,RTSTRUCT" # comma separated values represent 'or'-logic
            },
            "dag_ids": {
                    <dag id to trigger>: {
                    "fetch_method": "copy",
                    "single_execution" : false,
                    "depends_on": "service-extract-metadata", # another dag from autotrigger, if current dag depends on the execution of another dag,
                    "get_settings_from_api": true, # make a request to settings backend to get dag settings using the dag name
                    "delay": 10 # integer in seconds, if one dag requires a depends on dag to finished executions.
                    }
            }
        }]

    Optional keys next to "search_tags":

    * "after_import": true - trigger once the series is in the PACS and the metadata
      index. Such entries are handled only by an instance of this operator with
      after_import=True. The triggered workflow gets the series by its UID
      ("fetch_method" is ignored), and only a workflow that the project of the series is
      allowed to run is triggered.
    * "projects": ["<project id>"] - only for series of these projects. Without it, for
      series of every project.

    **Outputs:**

    * all workflows with predefined trigger rules are triggered
    """

    def trigger_it(self, triggering):
        dag_id = triggering["dag_id"]
        dag_run_id = triggering["dag_run_id"]
        conf = triggering["conf"]
        print("#")
        print(f"# Triggering dag-id: {dag_id}")
        print(f"# Dag run id: '{dag_run_id}'")
        print(f"# conf: {conf}")
        print("#")
        trigger(dag_id=dag_id, run_id=dag_run_id, conf=conf, replace_microseconds=False)
        print(f"# Triggered! ")

    def get_project_form(self, project_identifier):
        """
        Project of the incoming series for conf["project_form"], looked up in AII by the raw
        (0012,0020) ClinicalTrialProtocolID value (short_id or name), as
        LocalAssignDataToProjectOperator does. An unknown or missing value falls back to the
        admin project instead of failing the run, like the data assignment itself.
        """
        aii_projects = f"http://aii-service.{SERVICES_NAMESPACE}.svc:8080/projects"
        if project_identifier:
            response = requests.get(f"{aii_projects}/{project_identifier}")
            if response.ok:
                return response.json()
            if self.after_import and response.status_code != 404:
                # An unavailable service is no unknown project: the retry of the task
                # triggers the workflow in the right one.
                response.raise_for_status()
            print(f"# project '{project_identifier}' not found -> using admin project")
        response = requests.get(f"{aii_projects}/admin")
        response.raise_for_status()
        return response.json()

    def set_data_input(self, dag_id, dcm_path, dag_run_id, series_uid, conf={}):
        print("Set input data")
        print(f"# conf: {conf}")
        print("#")
        if "fetch_method" in conf and conf["fetch_method"].lower() == "copy":
            print("# Searching DAG-id in DagBag:")
            for dag in DagBag().dags.values():
                if dag.dag_id == dag_id:
                    print(f"# found dag_id: {dag.dag_id}")
                    for task in dag.tasks:
                        if "LocalGetInputDataOperator" == task.__class__.__name__:
                            print(
                                f"# found LocalGetInputDataOperator task: {task.name}"
                            )
                            get_input_dir_name = task.operator_out_dir
                            target = os.path.join(
                                self.airflow_workflow_dir,
                                dag_run_id,
                                "batch",
                                series_uid,
                                get_input_dir_name,
                            )
                            print(f"# Copy data to: {target}")
                            shutil.copytree(src=dcm_path, dst=target)
                            print("#")
                            break
                    break
        else:
            print(f"# Using PACS fetch-method !")

            if "data_form" not in conf or "identifiers" not in conf["data_form"]:
                conf["data_form"] = {"identifiers": []}
            conf["data_form"]["identifiers"].append(series_uid)

        return conf

    def order_trigger_items(self, triggering_list: list):
        """
        Reorders a list of triggering DAGs based on their dependencies and returns the reordered list.

        This function takes a list of trigger items, each containing configuration details. If an item
        has a "depends_on" field in its configuration, it is placed after the item it depends on in the
        reordered list. Items without dependencies are added directly to the reordered list. If an item
        depends on something that hasn't been added yet, it is temporarily cached and added at the end.
        A message is printed indicating how many items have been deferred to the end due to unmet
        dependencies.

        Args:
            triggering_list (list): A list of dictionaries where each dictionary represents a triggering
                                    item with at least "dag_id" and "conf" fields. The "conf" field can
                                    include a "depends_on" key indicating dependency on another DAG.

        Returns:
            list: A reordered list of triggering items with dependencies considered.

        Raises:
            AssertionError: If the length of the reordered list doesn't match the input list, indicating
                            a possible logic error.
        """
        reordered_list = []
        already_added_dag = []
        cached = []
        for triggering in triggering_list:
            if "depends_on" not in triggering["conf"]:
                reordered_list.append(triggering)
                already_added_dag.append(triggering["dag_id"])
                continue

            conf = triggering["conf"]
            if conf["depends_on"] in already_added_dag:
                reordered_list.append(triggering)
                already_added_dag.append(triggering["dag_id"])
            else:
                cached.append(triggering)
            del conf["depends_on"]

        if len(cached) > 0:
            print(f"{len(cached)} items have been shifted to the last.")

        reordered_list = reordered_list + cached
        assert len(reordered_list) == len(triggering_list)

        return reordered_list

    def get_workflow_settings_from_api(self, workflow_name: str):
        """
        Retrieves workflow settings from the backend API for a given workflow name.

        Converts the workflow name to camel case, constructs the API URL, and sends a GET request
        to fetch settings. If the request succeeds, returns the 'properties' field from the response.
        If the request fails or 'properties' is not present, returns an empty dictionary.

        Args:
            workflow_name (str): The name of the workflow whose settings are to be retrieved.

        Returns:
            dict: The properties of the workflow settings if available, otherwise an empty dictionary.

        Raises:
            Exception: If the API request fails with a non-200 status code.
        """
        client_endpoint = (
            f"http://kaapana-backend-service.{SERVICES_NAMESPACE}.svc:5000"
        )
        # convert the workflow name / DAG name to camel_case, since dag names are stored in
        # camel case in the backend
        workflow_settings_url = (
            f"{client_endpoint}/settings/workflows/{camel_case(workflow_name)}"
        )
        try:
            res = requests.get(
                workflow_settings_url,
                headers={"X-Forwarded-Preferred-Username": "system"},
            )
            if res.status_code != 200:
                raise Exception(f"ERROR: [{res.status_code}] {res.text}")
        except Exception as e:
            print(f"Request to get settings {workflow_name} threw an error.", e)

        result = res.json()
        if "properties" in result["value"]:
            return result["value"]["properties"]
        else:
            return {}

    def fulfills_search_tags(self, incoming_dcm, search_tags):
        """A tag that the series does not have is no condition."""
        fullfills_all_search_tags = True
        for search_key, search_value in search_tags.items():
            print(f"# search_tag: {search_key}")
            dicom_tag = search_key.split(",")
            if dicom_tag not in incoming_dcm:
                print(
                    f"# dicom_tag: {dicom_tag} could not be found in incoming dcm file -> skipping"
                )
                continue
            incoming_tag_value = (
                str(incoming_dcm[dicom_tag].value).lower()
                if (dicom_tag in incoming_dcm)
                else ""
            )
            search_tag_values = search_value.lower().split(",")
            print(f"# incoming_tag_value: {incoming_tag_value}")
            print(f"# search_tag_values:  {search_tag_values}")
            if incoming_tag_value not in search_tag_values:
                print(f"# No match identified for tag {dicom_tag}")
                fullfills_all_search_tags = False
            else:
                print(f"# Match for tag {dicom_tag}! -> triggering")
            print(f"#")
        return fullfills_all_search_tags

    def apply_trigger_settings(self, triggering):
        conf = triggering["conf"]
        # 'delay' autotrigger rule,
        # integer in seconds, if one dag requires an earlier excuted autotriggered dag
        # to finished executions.
        if "delay" in conf:
            print(f"Delaying {triggering['dag_id']} by {conf['delay']} seconds.")
            time.sleep(conf["delay"])
            # delete `delay` from the config
            del conf["delay"]
        if "get_settings_from_api" in conf and conf["get_settings_from_api"]:
            # make a request to settings backend to get dag settings using the dag name
            # remove the service prefix from the service dag name
            workflow_form = self.get_workflow_settings_from_api(
                ignore_service_prefix(triggering["dag_id"])
            )
            if "service" not in triggering["dag_id"]:
                workflow_form["username"] = "system"
            conf["workflow_form"] = workflow_form
            # delete `get_settings_from_api` from the config
            del conf["get_settings_from_api"]

    def get_series_project(self, batch_element_dir, project_forms):
        """
        Project of an imported series, or None if the series triggers nothing: test data,
        and data of an archived project, where nobody can start the workflow either. It is
        read from the metadata JSON, because the import removes the project from the DICOM
        files.
        """
        (metadata_file,) = glob(join(batch_element_dir, self.metadata_dir, "*.json"))
        with open(metadata_file, "r") as f:
            metadata = json.load(f)
        identifier = metadata.get("00120020 ClinicalTrialProtocolID_keyword")
        if isinstance(identifier, list):
            identifier = identifier[0] if identifier else None
        # The value the sender wrote, where the metadata keeps it beside the project.
        sent = metadata.get("RequestedClinicalTrialProtocolID_keyword")
        if {str(identifier).lower(), str(sent).lower()} & {
            "dicom-test",
            "phantom-example",
        }:
            return None
        if identifier not in project_forms:
            project_forms[identifier] = self.get_project_form(identifier)
        if project_forms[identifier].get("is_archived"):
            return None
        return project_forms[identifier]

    def get_allowed_dags(self, project_id):
        """The workflows a project is allowed to run."""
        response = requests.get(
            f"http://aii-service.{SERVICES_NAMESPACE}.svc:8080/projects/{project_id}/software-mappings",
            timeout=30,
        )
        response.raise_for_status()
        return {mapping["software_uuid"] for mapping in response.json()}

    def trigger_after_import(self, dag_run):
        """
        Handles the trigger rules with "after_import". A failure does not keep the other
        rules and series from being handled; it is raised at the end, so the task is
        retried.
        """
        failures = []
        rules = []
        for rule_file in sorted(glob(TRIGGER_RULE_FILES)):
            try:
                with open(rule_file, "r") as f:
                    rules += [
                        (f"{rule_file}[{idx}]", entry)
                        for idx, entry in enumerate(json.load(f))
                        if entry.get("after_import")
                    ]
            except Exception as e:
                failures.append(f"{rule_file}: {e!r}")
        print(f"# Found {len(rules)} auto-trigger configurations for imported data")

        triggerings = {}
        project_forms = {}
        allowed_dags = {}
        batch_dir = join(self.airflow_workflow_dir, dag_run.run_id, "batch")
        for batch_element_dir in sorted(glob(join(batch_dir, "*"))) if rules else []:
            input_files = glob(join(batch_element_dir, self.operator_in_dir, "*.dcm"))
            if not input_files:
                print(f"# No input files in {batch_element_dir} -> skipping")
                continue
            try:
                incoming_dcm = pydicom.dcmread(input_files[0], stop_before_pixels=True)
                series_uid = str(incoming_dcm[0x0020, 0x000E].value)
                project = self.get_series_project(batch_element_dir, project_forms)
                if project is None:
                    print(
                        f"# {batch_element_dir}: test data or archived project -> skipping"
                    )
                    continue
                if project["id"] not in allowed_dags:
                    allowed_dags[project["id"]] = self.get_allowed_dags(project["id"])
            except Exception as e:
                failures.append(f"{batch_element_dir}: {e!r}")
                continue

            for source, rule in rules:
                try:
                    projects = rule.get("projects")
                    if projects is not None and project["id"] not in projects:
                        continue
                    if not self.fulfills_search_tags(incoming_dcm, rule["search_tags"]):
                        continue
                    for dag_id, rule_conf in rule["dag_ids"].items():
                        if dag_id not in allowed_dags[project["id"]]:
                            print(
                                f"# Project {project['id']} may not run '{dag_id}' -> skipping"
                            )
                            continue
                        # Without single_execution, the series of one project share a run.
                        scope = (
                            series_uid
                            if rule_conf.get("single_execution")
                            else project["id"]
                        )
                        key = f"{dag_run.run_id}/{source}/{scope}"
                        if (dag_id, key) not in triggerings:
                            conf = copy.deepcopy(rule_conf)
                            if conf.pop("fetch_method", "").lower() == "copy":
                                print(
                                    f"# fetch_method copy of '{dag_id}' is ignored after the import"
                                )
                            if "service" not in dag_id:
                                conf.setdefault("workflow_form", {}).setdefault(
                                    "username", "system"
                                )
                            conf["project_form"] = project
                            conf["auto_trigger_key"] = key
                            triggerings[(dag_id, key)] = {
                                "dag_id": dag_id,
                                "conf": conf,
                            }
                        self.set_data_input(
                            dag_id=dag_id,
                            dcm_path=None,
                            dag_run_id=None,
                            series_uid=series_uid,
                            conf=triggerings[(dag_id, key)]["conf"],
                        )
                except Exception as e:
                    failures.append(f"{source}: {e!r}")

        for triggering in self.order_trigger_items(list(triggerings.values())):
            try:
                self.apply_trigger_settings(triggering)
                self.trigger_once(triggering, dag_run)
            except DagNotFound as e:
                # a deleted workflow or an uninstalled extension
                print(f"# {e} -> skipping")
            except Exception as e:
                failures.append(f"{triggering['dag_id']}: {e!r}")

        if failures:
            raise AirflowException("Auto-trigger failed for " + "; ".join(failures))

    def trigger_once(self, triggering, dag_run):
        """
        Triggers a workflow unless an earlier try of this task did. The run id is the same
        in every try: <dag id>-<second of the import run><6 digits from auto_trigger_key>,
        the format of generate_run_id, which other components parse. The key in the conf
        tells a run of this rule and series from one that got the same digits.
        """
        key = triggering["conf"]["auto_trigger_key"]
        timestamp = search(r"-(\d{12})\d{6}$", dag_run.run_id)
        second = (
            timestamp.group(1)
            if timestamp
            else dag_run.execution_date.strftime("%y%m%d%H%M%S")
        )
        candidate = 0
        for _ in range(TRIGGER_ATTEMPTS):
            digest = hashlib.sha256(f"{key}/{candidate}".encode()).hexdigest()
            run_id = (
                f"{triggering['dag_id']}-{second}{int(digest, 16) % 1_000_000:06d}"
            )
            existing = DagRun.find(dag_id=triggering["dag_id"], run_id=run_id)
            if existing:
                if (existing[0].conf or {}).get("auto_trigger_key") == key:
                    print(f"# {run_id} is already triggered")
                    return
                candidate += 1
                continue
            try:
                self.trigger_it({**triggering, "dag_run_id": run_id})
                return
            except (DagRunAlreadyExists, IntegrityError) as e:
                # A parallel trigger took the run id or the execution date, which Airflow
                # keeps unique per DAG. The next round looks the run id up again and
                # uses a new execution date.
                print(f"# Trigger collided with an existing run: {type(e).__name__}")
                time.sleep(random.uniform(0.01, 0.1))
        raise AirflowException(f"no free run id in {TRIGGER_ATTEMPTS} attempts")

    def start(self, ds, **kwargs):
        print("# ")
        print("# Starting LocalAutoTriggerOperator...")
        print("# ")
        print(kwargs)
        if self.after_import:
            self.trigger_after_import(kwargs["dag_run"])
            return
        trigger_rule_list = []
        for filePath in glob(TRIGGER_RULE_FILES):
            with open(filePath, "r") as f:
                print(f"Found auto-trigger configuration: {filePath}")
                trigger_rule_list = trigger_rule_list + [
                    entry for entry in json.load(f) if not entry.get("after_import")
                ]

        print("# ")
        print(
            f"# Found {len(trigger_rule_list)} auto-trigger configurations -> start processing ..."
        )
        print("# ")

        batch_folders = sorted(
            [
                f
                for f in glob(
                    join(
                        self.airflow_workflow_dir,
                        kwargs["dag_run"].run_id,
                        "batch",
                        "*",
                    )
                )
            ]
        )
        triggering_list = []
        project_forms = {}
        for batch_element_dir in batch_folders:
            print("#")
            print(f"# Processing batch-element {batch_element_dir}")
            print("#")

            element_input_dir = join(batch_element_dir, self.operator_in_dir)

            # check if input dir present
            if not exists(element_input_dir):
                print("#")
                print(f"# Input-dir: {element_input_dir} does not exists!")
                print("# -> skipping")
                print("#")
                continue

            input_files = glob(join(element_input_dir, "*.dcm"), recursive=False)
            print(f"# Found {len(input_files)} input-files!")

            incoming_dcm = pydicom.dcmread(input_files[0])
            project_identifier = (
                str(incoming_dcm[0x0012, 0x0020].value)
                if (0x0012, 0x0020) in incoming_dcm
                else None
            )
            dcm_dataset = project_identifier.lower() if project_identifier else "N/A"
            # one AII lookup per project, not per series of the incoming batch
            if project_identifier not in project_forms:
                project_forms[project_identifier] = self.get_project_form(
                    project_identifier
                )
            series_uid = str(incoming_dcm[0x0020, 0x000E].value)

            print("#")
            print(f"# dcm_dataset:     {dcm_dataset}")
            print(f"# series_uid:      {series_uid}")
            print("#")

            for idx, config_entry in enumerate(trigger_rule_list):
                print(f"# Checking trigger-rule: {idx}")
                projects = config_entry.get("projects")
                if (
                    projects is not None
                    and project_forms[project_identifier]["id"] not in projects
                ):
                    print("# Not for the project of the series -> skipping")
                    continue
                if self.fulfills_search_tags(incoming_dcm, config_entry["search_tags"]):
                    for (
                        dag_id,
                        conf,
                    ) in config_entry["dag_ids"].items():
                        if dag_id == "service-extract-metadata" or (
                            dcm_dataset != "dicom-test"
                            and dcm_dataset != "phantom-example"
                        ):
                            print(f"# Triggering '{dag_id}'")
                            single_execution = False
                            if "single_execution" in conf and conf["single_execution"]:
                                # if it is a batch, still process triggered dag witout batch-processing
                                print("Single execution enabled for dag!")
                                single_execution = True
                            if single_execution:
                                dag_run_id = generate_run_id(dag_id)
                            else:
                                dag_run_id = ""
                                for triggering in triggering_list:
                                    if dag_id == triggering["dag_id"]:
                                        dag_run_id = triggering["dag_run_id"]
                                        conf = triggering["conf"]
                                        break
                                if not dag_run_id:
                                    dag_run_id = generate_run_id(dag_id)
                            conf = self.set_data_input(
                                dag_id=dag_id,
                                dcm_path=element_input_dir,
                                dag_run_id=dag_run_id,
                                series_uid=series_uid,
                                conf=conf,
                            )
                            conf["project_form"] = project_forms[project_identifier]
                            if not single_execution:
                                for i in range(len(triggering_list)):
                                    if triggering_list[i]["dag_id"] == dag_id:
                                        del triggering_list[i]
                                        break

                            triggering_list.append(
                                {
                                    "dag_id": dag_id,
                                    "conf": conf,
                                    "dag_run_id": dag_run_id,
                                }
                            )

        # try reordering the DAGS if any DAG has `depends_on` properties
        # set on its trigger rule and depends another DAG to be executed
        # first.
        triggering_list = self.order_trigger_items(triggering_list)
        for triggering in triggering_list:
            self.apply_trigger_settings(triggering)
            self.trigger_it(triggering)

    def __init__(
        self,
        dag,
        name="auto-dag-trigger",
        after_import=False,
        metadata_operator=None,
        **kwargs,
    ):
        """
        :param after_import: Handle only the trigger rules with "after_import" instead of
            those without.
        :param metadata_operator: Provides the metadata JSON of each series. Required with
            after_import.
        """
        self.after_import = after_import
        self.metadata_dir = (
            metadata_operator.operator_out_dir if metadata_operator else None
        )
        super().__init__(dag=dag, name=name, python_callable=self.start, **kwargs)
