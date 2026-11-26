# File: awssecurityhub_connector.py
#
# Copyright (c) 2019-2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.
#
#
import ast
import hashlib
import ipaddress
import json
import re
from datetime import datetime, timedelta, timezone
from enum import Enum, auto

import phantom.app as phantom
import requests
from boto3 import Session, client
from botocore.config import Config
from phantom.action_result import ActionResult
from phantom.base_connector import ActionCancelException, BaseConnector

from awssecurityhub_consts import *


SECURITY_HUB_TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}(?::?\d{2})?)")


class RetVal(tuple):
    def __new__(cls, val1, val2=None):
        return tuple.__new__(RetVal, (val1, val2))


class IngestionOutcome(Enum):
    HANDLED = auto()
    RETRY = auto()
    REJECTED = auto()


class AwsSecurityHubConnector(BaseConnector):
    def __init__(self):
        # Call the BaseConnectors init first
        super().__init__()

        self._state = None
        self._region = None
        self._access_key = None
        self._secret_key = None
        self._session_token = None
        self._proxy = None

        # Variable to hold a base_url in case the app makes REST calls
        # Do note that the app json defines the asset config, so please
        # modify this as you deem fit.
        self._base_url = None

    @staticmethod
    def _sanitize_action_parameters(param):
        return {key: value for key, value in param.items() if key != "credentials"}

    def _handle_get_ec2_role(self):
        session = Session(region_name=self._region)
        credentials = session.get_credentials()
        return credentials

    def initialize(self):
        self._state = self.load_state()
        if not isinstance(self._state, dict):
            self.debug_print("Resetting the state file with the default format")
            self._state = {"app_version": self.get_app_json().get("app_version")}
            return self.set_status(phantom.APP_ERROR, AWSSECURITYHUB_STATE_FILE_CORRUPT_ERROR)

        config = self.get_config()

        # integer validation for 'poll_now_days' configuration parameter
        ret_val, self._poll_now_days = self._validate_integer(self, config["poll_now_days"], AWSSECURITYHUB_POLL_NOW_DAYS_KEY)
        if phantom.is_fail(ret_val):
            return self.get_status()

        # integer validation for 'scheduled_poll_days' configuration parameter
        ret_val, self._scheduled_poll_days = self._validate_integer(self, config["scheduled_poll_days"], AWSSECURITYHUB_SCHEDULED_POLL_DAYS_KEY)
        if phantom.is_fail(ret_val):
            return self.get_status()

        self._region = AWSSECURITYHUB_REGION_DICT.get(config["region"])
        if not self._region:
            return self.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_REGION_INVALID)

        if config.get("use_role"):
            credentials = self._handle_get_ec2_role()
            if not credentials:
                return self.set_status(phantom.APP_ERROR, "Failed to get EC2 role credentials")

            self._access_key = credentials.access_key
            self._secret_key = credentials.secret_key
            self._session_token = credentials.token

            return phantom.APP_SUCCESS

        self._access_key = config.get("access_key")
        self._secret_key = config.get("secret_key")

        if not (self._access_key and self._secret_key):
            return self.set_status(phantom.APP_ERROR, AWSSECURITYHUB_BAD_ASSET_CONFIG_ERROR_MESSAGE)

        self._proxy = {}
        env_vars = config.get("_reserved_environment_variables", {})
        if "HTTP_PROXY" in env_vars:
            self._proxy["http"] = env_vars["HTTP_PROXY"]["value"]
        if "HTTPS_PROXY" in env_vars:
            self._proxy["https"] = env_vars["HTTPS_PROXY"]["value"]

        return phantom.APP_SUCCESS

    def finalize(self):
        return self.save_state(self._state)

    def _get_error_message_from_exception(self, e):
        """
        Get appropriate error message from the exception.
        :param e: Exception object
        :return: error message
        """

        error_code = AWSSECURITYHUB_ERROR_CODE_UNAVAILABLE
        error_message = AWSSECURITYHUB_ERROR_MESSAGE_UNAVAILABLE

        self.error_print("Error occurred.", e)

        try:
            if hasattr(e, "args"):
                if len(e.args) > 1:
                    error_code = e.args[0]
                    error_message = e.args[1]
                elif len(e.args) == 1:
                    error_message = e.args[0]
        except Exception as e:
            self.error_print(f"Error occurred while fetching exception information. Details: {e!s}")

        if not error_code:
            error_text = f"Error Message: {error_message}"
        else:
            error_text = f"Error Code: {error_code}. Error Message: {error_message}"

        return error_text

    def _validate_integer(self, action_result, parameter, key, allow_zero=False):
        """This method is to check if the provided input parameter value
        is a non-zero positive integer and returns the integer value of the parameter itself.

        :param action_result: Action result or BaseConnector object
        :param parameter: input parameter
        :param key: input parameter message key
        :allow_zero: whether zero should be considered as valid value or not
        :return: integer value of the parameter or None in case of failure
        """

        if parameter is not None:
            try:
                if not float(parameter).is_integer():
                    return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_VALID_INT_MESSAGE.format(param=key)), None

                parameter = int(parameter)
            except Exception:
                return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_VALID_INT_MESSAGE.format(param=key)), None

            if parameter < 0:
                return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_NON_NEG_INT_MESSAGE.format(param=key)), None
            if not allow_zero and parameter == 0:
                return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_NON_NEG_NON_ZERO_INT_MESSAGE.format(param=key)), None

        return phantom.APP_SUCCESS, parameter

    def _create_client(self, action_result, service="securityhub", param=None):
        boto_config = None
        if self._proxy:
            boto_config = Config(proxies=self._proxy)

        # Try to get and use temporary assume role credentials from parameters
        temp_credentials = dict()
        if param and "credentials" in param:
            try:
                temp_credentials = ast.literal_eval(param["credentials"])
                self._access_key = temp_credentials.get("AccessKeyId", "")
                self._secret_key = temp_credentials.get("SecretAccessKey", "")
                self._session_token = temp_credentials.get("SessionToken", "")

                self.save_progress("Using temporary assume role credentials for action")
            except Exception as e:
                return action_result.set_status(phantom.APP_ERROR, f"Failed to get temporary credentials: {e}")

        try:
            if self._access_key and self._secret_key:
                self.debug_print("Creating boto3 client with API keys")
                self._client = client(
                    service,
                    region_name=self._region,
                    aws_access_key_id=self._access_key,
                    aws_secret_access_key=self._secret_key,
                    aws_session_token=self._session_token,
                    config=boto_config,
                )
            else:
                self.debug_print("Creating boto3 client without API keys")
                self._client = client(service, region_name=self._region, config=boto_config)

        except Exception as e:
            error = self._get_error_message_from_exception(e)
            return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_BOTO3_CLIENT_NOT_CREATED.format(error=error))

        return phantom.APP_SUCCESS

    def _make_boto_call(self, action_result, method, **kwargs):
        try:
            boto_func = getattr(self._client, method)
        except AttributeError:
            return RetVal(action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_INVALID_METHOD.format(method=method)), None)

        try:
            resp_json = boto_func(**kwargs)
        except Exception as e:
            error = self._get_error_message_from_exception(e)
            return RetVal(action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_BOTO3_CALL_FAILED.format(error=error)), None)

        return phantom.APP_SUCCESS, resp_json

    def _handle_test_connectivity(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        self.save_progress("Connecting to endpoint")

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        ret_val, _ = self._make_boto_call(action_result, "get_findings", MaxResults=1)

        if phantom.is_fail(ret_val):
            self.save_progress(AWSSECURITYHUB_ERROR_TEST_CONNECTIVITY)
            return ret_val

        self.save_progress(AWSSECURITYHUB_SUCC_TEST_CONNECTIVITY)
        return action_result.set_status(phantom.APP_SUCCESS)

    def _create_container(self, finding):
        """This function is used to create the container in Splunk SOAR using finding data.

        :param finding: Data of single finding
        :return: container ID and any error message
        """

        container_dict = {}
        container_dict["name"] = finding["Title"]
        container_dict["source_data_identifier"] = finding["Id"]
        container_dict["description"] = finding["Description"]

        container_creation_status, container_creation_message, container_id = self.save_container(container=container_dict)

        if phantom.is_fail(container_creation_status):
            return None, container_creation_message

        return container_id, None

    def _create_artifacts(self, finding, container_id):
        """This function is used to create artifacts in given container using finding data.

        :param finding: Data of single finding
        :param container_id: ID of container in which we have to create the artifacts
        :return: status(success/failure), message
        """

        artifacts = []

        for resource in finding.pop("Resources"):
            resource_artifact = {}
            resource_artifact["name"] = "{} Resource Artifact".format(resource["Type"])
            resource_artifact["container_id"] = container_id
            resource_artifact["source_data_identifier"] = resource["Id"]
            resource_artifact["cef"] = {}

            # Flatten the JSON, by moving the Details up one level
            if "Details" in resource:
                resource_artifact["cef"].update(resource.pop("Details"))
            resource_artifact["cef"].update(resource)
            resource_artifact["cef_types"] = AWSSECURITYHUB_RESOURCE_CEF_TYPES

            # Extract the InstanceId from the ARN
            if "instance/" in resource["Id"]:
                resource_artifact["cef"]["InstanceId"] = resource["Id"].split("instance/")[1]
                if resource["Type"] == "AwsEc2Instance":
                    resource_artifact["cef_types"]["InstanceId"] = ["aws ec2 instance id"]

            artifacts.append(resource_artifact)

        finding_artifact = {}
        finding_artifact["name"] = "Finding Artifact"
        finding_artifact["container_id"] = container_id
        finding_artifact["source_data_identifier"] = finding["Id"]
        finding_artifact["cef"] = finding
        finding_artifact["cef_types"] = AWSSECURITYHUB_FINDING_CEF_TYPES
        artifacts.append(finding_artifact)

        create_artifact_status, create_artifact_message, _ = self.save_artifacts(artifacts)

        if phantom.is_fail(create_artifact_status):
            return phantom.APP_ERROR, create_artifact_message

        return phantom.APP_SUCCESS, "Artifacts created successfully"

    @staticmethod
    def _finding_validation_error(finding):
        if not isinstance(finding, dict):
            return "finding must be an object"
        for field in ("Id", "Title"):
            if not isinstance(finding.get(field), str) or not finding[field].strip():
                return f"{field} must be a non-empty string"
        if not isinstance(finding.get("Description"), str):
            return "Description must be a string"
        resources = finding.get("Resources")
        if not isinstance(resources, list):
            return "Resources must be a list"
        for resource in resources:
            if not isinstance(resource, dict) or not all(isinstance(resource.get(key), str) for key in ("Id", "Type")):
                return "each resource must have a string Id and Type"
            if "Details" in resource and not isinstance(resource["Details"], dict):
                return "resource Details must be an object"
        return None

    def _save_finding(self, finding):
        try:
            container_id, error = self._create_container(finding)
            if not container_id:
                return f"container save failed: {error or 'no container ID returned'}"
            status, message = self._create_artifacts(finding, container_id)
            if phantom.is_fail(status):
                return f"artifact save failed: {message}"
        except ActionCancelException:
            raise
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"
        return None

    def _ingest_finding(self, finding, failed_attempts, source=""):
        fields = finding if isinstance(finding, dict) else {}
        reference = f"{fields.get('Id')!r} (product {fields.get('ProductArn')!r}, updated {fields.get('UpdatedAt')!r}{source})"
        if error := self._finding_validation_error(finding):
            self.save_progress(f"Rejected Security Hub finding {reference}: {error}")
            return IngestionOutcome.REJECTED

        if error := self._save_finding(finding):
            attempt = failed_attempts + 1
            if attempt >= AWSSECURITYHUB_FINDING_MAX_ATTEMPTS:
                self.save_progress(
                    f"Stopped retrying Security Hub finding {reference} after {attempt} failed saves. Last error: {error[:500]!r}"
                )
                return IngestionOutcome.REJECTED
            self.save_progress(f"Could not save Security Hub finding {reference} (attempt {attempt}); will retry. Error: {error[:500]!r}")
            return IngestionOutcome.RETRY

        return IngestionOutcome.HANDLED

    @staticmethod
    def _decode_sqs_findings(body):
        if not isinstance(body, str):
            return None, "message body must be a string"
        try:
            event = json.loads(body)
        except ValueError:
            return None, "message body is not JSON"
        detail = event.get("detail") if isinstance(event, dict) else None
        if not isinstance(detail, dict):
            return None, "detail must be an object"
        findings = detail.get("findings")
        if not isinstance(findings, list) or not findings:
            return None, "detail.findings must be a non-empty list"
        return findings, None

    def _poll_from_sqs(self, action_result, url, max_containers, param):
        if phantom.is_fail(self._create_client(action_result, "sqs", param)):
            return None

        self.debug_print(f"Max containers to poll for: {max_containers}")

        message_records = []
        records_by_id = {}
        deferred = False
        remaining = max_containers
        message_progress = self._state.setdefault("sqs_message_progress", {})
        deferred_message_ids = self._state.setdefault("sqs_deferred_message_ids", [])
        if not isinstance(deferred_message_ids, list):
            deferred_message_ids = self._state["sqs_deferred_message_ids"] = []
        while remaining > 0:
            ret_val, response = self._make_boto_call(
                action_result, "receive_message", QueueUrl=url, MaxNumberOfMessages=AWSSECURITYHUB_SQS_MESSAGE_LIMIT
            )
            if phantom.is_fail(ret_val):
                return None

            messages = response.get("Messages", [])
            if not messages:
                break

            priority_order = {message_id: index for index, message_id in enumerate(deferred_message_ids)}
            received_messages = sorted(messages, key=lambda message: priority_order.get(message.get("MessageId"), len(priority_order)))
            record_count = len(message_records)
            for message_index, message in enumerate(received_messages):
                message_id = message.get("MessageId")
                receipt_handle = message.get("ReceiptHandle")
                if message_id in records_by_id:
                    if receipt_handle:
                        records_by_id[message_id]["receipt_handle"] = receipt_handle
                    continue
                if message_id in deferred_message_ids:
                    deferred_message_ids.remove(message_id)
                record = {"message_id": message_id, "receipt_handle": receipt_handle}
                message_body = message.get("Body")
                message_findings, rejection = self._decode_sqs_findings(message_body)
                if not message_id or not receipt_handle:
                    record["delivery_error"] = "message is missing its ID or receipt handle"
                    remaining -= 1
                elif rejection:
                    record["rejection"] = rejection
                    remaining -= 1
                else:
                    body_sha256 = hashlib.sha256(message_body.encode()).hexdigest()
                    saved_progress = message_progress.get(message_id, {})
                    if not isinstance(saved_progress, dict) or saved_progress.get("body_sha256") != body_sha256:
                        saved_progress = {}

                    occurrence_count = len(message_findings)
                    next_occurrence = saved_progress.get("next_occurrence", 0)
                    if not isinstance(next_occurrence, int) or not 0 <= next_occurrence < occurrence_count:
                        next_occurrence = 0
                    completed = set(saved_progress.get("completed_occurrences", []))
                    occurrence_order = [*range(next_occurrence, occurrence_count), *range(next_occurrence)]
                    pending = [(index, message_findings[index]) for index in occurrence_order if index not in completed]
                    selected = pending[:remaining]
                    deferred = deferred or len(selected) < len(pending)
                    record.update(
                        body_sha256=body_sha256,
                        occurrence_count=occurrence_count,
                        selected_occurrences=selected,
                        saved_progress=saved_progress,
                    )
                    # Fully handled messages still use a slot while their acknowledgement is retried.
                    remaining -= max(len(selected), 1)

                message_records.append(record)
                if message_id:
                    records_by_id[message_id] = record
                if remaining <= 0:
                    remaining_messages = received_messages[message_index + 1 :]
                    deferred = deferred or bool(remaining_messages)
                    for deferred_message in remaining_messages:
                        deferred_message_id = deferred_message.get("MessageId")
                        if deferred_message_id and deferred_message_id not in deferred_message_ids:
                            deferred_message_ids.append(deferred_message_id)
                    del deferred_message_ids[:-100]
                    break
            if len(message_records) == record_count:
                break

        return message_records, deferred

    def _ingest_sqs_messages(self, action_result, url, message_records):
        failed = False
        message_progress = self._state["sqs_message_progress"]
        for record in message_records:
            message_id = record["message_id"]
            if delivery_error := record.get("delivery_error"):
                self.save_progress(f"Could not process SQS message {message_id!r}: {delivery_error}")
                failed = True
                continue
            if rejection := record.get("rejection"):
                self.save_progress(f"Rejected SQS message {message_id!r}: {rejection}")
                failed = True
            else:
                progress = record["saved_progress"]
                completed = set(progress.get("completed_occurrences", []))
                attempts = progress.get("failed_attempts", {})
                selected = record["selected_occurrences"]
                for index, finding in selected:
                    key = str(index)
                    failed_attempts = attempts.get(key, 0)
                    result = self._ingest_finding(finding, failed_attempts, f", SQS message {message_id!r}, position {index}")
                    failed = failed or result != IngestionOutcome.HANDLED
                    if result == IngestionOutcome.RETRY:
                        attempts[key] = failed_attempts + 1
                    else:
                        completed.add(index)
                        attempts.pop(key, None)

                occurrence_count = record["occurrence_count"]
                next_occurrence = (selected[-1][0] + 1) % occurrence_count if selected else 0
                message_progress[message_id] = {
                    "body_sha256": record["body_sha256"],
                    "completed_occurrences": sorted(completed),
                    "failed_attempts": attempts,
                    "next_occurrence": next_occurrence,
                }
                if not set(range(occurrence_count)).issubset(completed):
                    continue

            status, _ = self._make_boto_call(action_result, "delete_message", QueueUrl=url, ReceiptHandle=record["receipt_handle"])
            if phantom.is_fail(status):
                failed = True
                self.save_progress(f"Could not acknowledge SQS message {message_id!r}; SQS may redeliver it")
            else:
                message_progress.pop(message_id, None)

        return failed

    def _get_scheduled_poll_start(self, now):
        fallback_start = now - timedelta(days=self._scheduled_poll_days)
        first_run = self._state.get("first_run", True) and "last_ingested_date" not in self._state
        state_key = "initial_poll_start" if first_run else "last_ingested_date"
        saved_start = self._state.get(state_key)
        parsed_start = self._parse_timestamp(saved_start)
        if parsed_start is not None and parsed_start <= now:
            return saved_start
        start = fallback_start.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self._state[state_key] = start
        return start

    @staticmethod
    def _parse_timestamp(value):
        if not isinstance(value, str):
            return None
        match = SECURITY_HUB_TIMESTAMP.fullmatch(value)
        if not match:
            return None
        base, fraction, zone = match.groups()
        if zone == "Z":
            zone = "+00:00"
        elif len(zone) == 3:
            zone += ":00"
        elif len(zone) == 5:
            zone = f"{zone[:3]}:{zone[3:]}"
        hours, minutes = map(int, zone[1:].split(":"))
        if minutes >= 60 or hours * 60 + minutes > 18 * 60:
            return None
        # Python 3.9 requires three or six fractional digits. Round down so
        # a checkpoint derived from this timestamp cannot skip a finding.
        microseconds = (fraction or "").ljust(6, "0")[:6]
        try:
            return datetime.fromisoformat(f"{base}.{microseconds}{zone}").astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None

    def _poll_from_security_hub(self, action_result, max_containers, param, poll_now):
        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return None

        now = datetime.now(timezone.utc)
        end_date = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self._poll_window_end = end_date
        if poll_now:
            days = self._poll_now_days
            filters = {"UpdatedAt": [{"DateRange": {"Value": days, "Unit": "DAYS"}}]}
        else:
            start_date = self._get_scheduled_poll_start(now)
            filters = {"UpdatedAt": [{"Start": start_date, "End": end_date}]}

        findings = self._paginator("get_findings", filters, max_containers, action_result)

        if findings is None:
            return None

        return findings

    def _ingest_direct_findings(self, findings, poll_now):
        retry_state = {} if poll_now else self._state.get("direct_finding_attempts", {})
        window_end = self._parse_timestamp(self._poll_window_end)

        # An unusable timestamp cannot advance the checkpoint.
        dated_findings = []
        for finding in findings:
            fields = finding if isinstance(finding, dict) else {}
            timestamp = self._parse_timestamp(fields.get("UpdatedAt"))
            if timestamp is not None and timestamp > window_end:
                timestamp = None
            dated_findings.append((timestamp, finding))
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        dated_findings.sort(key=lambda item: item[0] or earliest)

        checkpoint = None
        blocked = False
        failed = False
        retained_attempts = {}
        for timestamp, finding in dated_findings:
            fields = finding if isinstance(finding, dict) else {}
            identity = [fields.get(name) for name in ("ProductArn", "Id", "UpdatedAt")]
            if not identity[1]:
                identity.append(finding)
            key = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
            attempts = retry_state.get(key, 0)
            if attempts >= AWSSECURITYHUB_FINDING_MAX_ATTEMPTS:
                retained_attempts[key] = (timestamp, attempts)
            else:
                result = self._ingest_finding(finding, attempts)
                failed = failed or result != IngestionOutcome.HANDLED
                if result == IngestionOutcome.RETRY:
                    retained_attempts[key] = (timestamp, attempts + 1)
                    blocked = True
                elif result == IngestionOutcome.REJECTED:
                    retained_attempts[key] = (timestamp, AWSSECURITYHUB_FINDING_MAX_ATTEMPTS)

            if not blocked and timestamp is not None:
                checkpoint = timestamp

        if not poll_now:
            if checkpoint is None and not blocked:
                checkpoint = window_end
            if checkpoint is not None:
                previous = self._state.get("last_ingested_date")
                if self._parse_timestamp(previous) != checkpoint:
                    self._state["last_ingested_date"] = checkpoint.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                self._state["first_run"] = False
                self._state.pop("initial_poll_start", None)
            self._state["direct_finding_attempts"] = {
                key: attempts
                for key, (timestamp, attempts) in retained_attempts.items()
                if checkpoint is None or timestamp is None or timestamp >= checkpoint
            }

        return failed

    def _handle_on_poll(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))
        container_count = int(param[phantom.APP_JSON_CONTAINER_COUNT])
        sqs_url = self.get_config().get("sqs_url")
        deferred = False
        if sqs_url:
            result = self._poll_from_sqs(action_result, sqs_url, container_count, param)
            if result is None:
                return action_result.get_status()
            message_records, deferred = result
            failed = self._ingest_sqs_messages(action_result, sqs_url, message_records)
        else:
            poll_now = self.is_poll_now()
            findings = self._poll_from_security_hub(action_result, container_count, param, poll_now)
            if findings is None:
                self.save_progress("Failed to get findings")
                return action_result.get_status()
            self.save_progress("Ingesting data" if findings else "No findings found")
            failed = self._ingest_direct_findings(findings, poll_now)

        if failed:
            return action_result.set_status(phantom.APP_ERROR, "Ingestion had failures. See poll progress for retries and rejections.")
        if deferred:
            return action_result.set_status(phantom.APP_SUCCESS, "Some SQS findings were deferred by the poll cap and remain queued for retry")
        return action_result.set_status(phantom.APP_SUCCESS)

    def _handle_get_findings(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        limit = param.get("limit")

        # integer validation for 'limit' action parameter
        ret_val, limit = self._validate_integer(action_result, limit, AWSSECURITYHUB_LIMIT_KEY)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        resource_id = param.get("resource_id")
        resource_ec2_ipv4_addresses = param.get("resource_ec2_ipv4_addresses")
        network_source_ipv4 = param.get("network_source_ipv4")
        network_source_mac = param.get("network_source_mac")
        resource_region = param.get("resource_region")
        is_archived = param.get("is_archived")

        filters = dict()

        if resource_id:
            filters.update({"ResourceId": [{"Value": resource_id, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]})

        if is_archived:
            filters.update({"RecordState": [{"Value": "ARCHIVED", "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]})
        else:
            filters.update({"RecordState": [{"Value": "ACTIVE", "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]})

        if resource_ec2_ipv4_addresses:
            ip_add_list = list()
            resource_ec2_ipv4_address_list = resource_ec2_ipv4_addresses.replace(" ", "").split(",")
            for ip_add in resource_ec2_ipv4_address_list:
                if ip_add:
                    try:
                        ipaddress.ip_address(str(ip_add))
                        ip_add_list.append({"Cidr": ip_add})
                    except Exception:
                        self.debug_print(
                            f"Resource ec2 IP validation failed for {ip_add}. Hence, skipping this IP address from being added to the filter."
                        )

            if not ip_add_list:
                return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_ALL_RESOURCE_IP_VALIDATION)

            filters.update({"ResourceAwsEc2InstanceIpV4Addresses": ip_add_list})

        if network_source_ipv4:
            ip_add_list = list()
            network_source_ipv4_list = network_source_ipv4.replace(" ", "").split(",")
            for ip_add in network_source_ipv4_list:
                if ip_add:
                    try:
                        ipaddress.ip_address(str(ip_add))
                        ip_add_list.append({"Cidr": ip_add})
                    except:
                        self.debug_print(
                            f"Resource ec2 IP validation failed for {ip_add}. Hence, skipping this IP address from being added to the filter."
                        )

            if not ip_add_list:
                return action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_ALL_NETWORK_IP_VALIDATION)

            filters.update({"NetworkSourceIpV4": ip_add_list})

        if network_source_mac:
            filters.update({"NetworkSourceMac": [{"Value": network_source_mac, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]})

        if resource_region:
            filters.update({"ResourceRegion": [{"Value": resource_region, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]})

        list_findings = self._paginator("get_findings", filters, limit, action_result)

        if list_findings is None:
            return action_result.get_status()

        for finding in list_findings:
            resources = finding.get("Resources")
            if resources:
                for resource in resources:
                    resource_type = resource.get("Type")
                    if resource_type and "AwsEc2Instance" == resource_type:
                        instance_list = resource.get("Id", "").split(":instance/i-")
                        if instance_list and len(instance_list) == 2:
                            resource["InstanceId"] = f"i-{instance_list[1]}"
            action_result.add_data(finding)

        summary = action_result.update_summary({})
        summary["total_findings"] = action_result.get_data_size()

        return action_result.set_status(phantom.APP_SUCCESS)

    def _paginator(self, method_name, filters, limit, action_result):
        list_items = list()
        requested_limit = int(limit) if limit else AWSSECURITYHUB_MAX_PAGINATION_ITEMS
        next_token = None
        seen_tokens = set()
        page_count = 0

        while True:
            page_count += 1
            if page_count > AWSSECURITYHUB_MAX_PAGINATION_PAGES:
                action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_PAGINATION_LIMIT_EXCEEDED)
                return None

            remaining = min(requested_limit, AWSSECURITYHUB_MAX_PAGINATION_ITEMS) - len(list_items)
            if remaining <= 0:
                return list_items
            page_allowance = min(AWSSECURITYHUB_MAX_PER_PAGE_LIMIT, remaining)

            if next_token:
                ret_val, response = self._make_boto_call(
                    action_result, method_name, Filters=filters, NextToken=next_token, MaxResults=page_allowance
                )
            else:
                ret_val, response = self._make_boto_call(action_result, method_name, Filters=filters, MaxResults=page_allowance)

            if phantom.is_fail(ret_val):
                return None

            page_findings = response.get("Findings", [])
            if not isinstance(page_findings, list) or len(page_findings) > page_allowance:
                action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_PAGINATION_PAGE_OVERSIZED)
                return None
            list_items.extend(page_findings)

            if limit and len(list_items) >= requested_limit:
                return list_items[:requested_limit]

            next_token = response.get("NextToken")
            if not next_token:
                break

            if len(list_items) >= AWSSECURITYHUB_MAX_PAGINATION_ITEMS:
                action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_PAGINATION_LIMIT_EXCEEDED)
                return None

            if next_token in seen_tokens:
                action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_PAGINATION_TOKEN_REPEATED)
                return None
            seen_tokens.add(next_token)

        return list_items

    def _handle_get_related_findings(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        findings_id = param["findings_id"]

        findings = self._get_findings_by_id(findings_id, None, action_result)
        if findings is None:
            return action_result.get_status()

        for finding in findings:
            for resource in finding.get("Resources") or []:
                resource_type = resource.get("Type")
                if resource_type and "AwsEc2Instance" == resource_type:
                    instance_list = resource.get("Id", "").split(":instance/i-")
                    if instance_list and len(instance_list) == 2:
                        resource["InstanceId"] = f"i-{instance_list[1]}"
            action_result.add_data(finding)

        summary = action_result.update_summary({})
        summary["total_findings"] = action_result.get_data_size()

        return action_result.set_status(phantom.APP_SUCCESS)

    def _validate_findings_id(self, findings_id, record_state, action_result):
        findings = self._get_findings_by_id(findings_id, AWSSECURITYHUB_MAX_PER_PAGE_LIMIT, action_result)
        if findings is None:
            return (False, False, None)

        finding = findings[0]
        if record_state and finding.get("RecordState") == record_state:
            action_result.set_status(phantom.APP_SUCCESS, AWSSECURITYHUB_ERROR_FINDING_ID_IN_RECORD_STATE.format(record_state=record_state))
            return (True, False, finding)
        return (True, True, finding)

    def _get_findings_by_id(self, findings_id, limit, action_result):
        filters = {"Id": [{"Comparison": AWSSECURITYHUB_EQUALS_CONSTS, "Value": findings_id}]}
        findings = self._paginator("get_findings", filters, limit, action_result)
        if findings is None:
            return None
        matches = [finding for finding in findings if isinstance(finding, dict) and finding.get("Id") == findings_id]
        if not matches:
            action_result.set_status(phantom.APP_ERROR, AWSSECURITYHUB_ERROR_INVALID_FINDING_ID)
            return None
        return matches

    def _handle_archive_findings(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        note = param.get("note")
        findings_id = param["findings_id"]
        note_time = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        valid_findings_id, to_archive, finding = self._validate_findings_id(findings_id, "ARCHIVED", action_result)

        if not (valid_findings_id and to_archive):
            return action_result.get_status()

        filters = {"Id": [{"Value": findings_id, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]}

        summary = action_result.update_summary({})
        summary["archive_note"] = "Added successfully"
        summary["archived_status"] = "Successful"

        # Add the note based on already existing add_note action's logic
        if note:
            overwrite = param.get("overwrite", False) or "Note" not in finding
            note = note + ("" if overwrite else ("\n\n" + finding["Note"]["Text"]))

            note1 = {"Text": "(Splunk SOAR - {} time is {}) {}".format("Archived updated", note_time, note), "UpdatedBy": "automation-splunk"}

            # Add the note
            ret_val, response = self._make_boto_call(action_result, "update_findings", Filters=filters, Note=note1, RecordState="ARCHIVED")
        else:
            ret_val, response = self._make_boto_call(action_result, "update_findings", Filters=filters, RecordState="ARCHIVED")
            summary["archive_note"] = "Note is not added as it is not provided in the input parameters of the action"

        if phantom.is_fail(ret_val):
            summary["archive_note"] = "Error occurred while adding note"
            summary["archived_status"] = "Failed"
            return action_result.get_status()

        action_result.add_data(response)

        return action_result.set_status(phantom.APP_SUCCESS)

    def _handle_unarchive_findings(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        note = param.get("note")
        findings_id = param["findings_id"]
        note_time = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        valid_findings_id, to_unarchive, finding = self._validate_findings_id(findings_id, "ACTIVE", action_result)

        if not (valid_findings_id and to_unarchive):
            return action_result.get_status()

        filters = {"Id": [{"Value": findings_id, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]}

        summary = action_result.update_summary({})
        summary["unarchive_note"] = "Added successfully"
        summary["unarchived_status"] = "Successful"

        # Add the note based on already existing add_note action's logic
        if note:
            overwrite = param.get("overwrite", False) or "Note" not in finding
            note = note + ("" if overwrite else ("\n\n" + finding["Note"]["Text"]))

            note1 = {"Text": "(Splunk SOAR - {} time is {}) {}".format("Unarchived updated", note_time, note), "UpdatedBy": "automation-splunk"}

            # Add the note
            ret_val, response = self._make_boto_call(action_result, "update_findings", Filters=filters, Note=note1, RecordState="ACTIVE")
        else:
            ret_val, response = self._make_boto_call(action_result, "update_findings", Filters=filters, RecordState="ACTIVE")
            summary["unarchive_note"] = "Note is not added as it is not provided in the input parameters of the action"

        if phantom.is_fail(ret_val):
            summary["unarchive_note"] = "Error occurred while adding note"
            summary["unarchived_status"] = "Failed"
            return action_result.get_status()

        action_result.add_data(response)

        return action_result.set_status(phantom.APP_SUCCESS)

    def _handle_add_note(self, param):
        action_result = self.add_action_result(ActionResult(self._sanitize_action_parameters(param)))

        if phantom.is_fail(self._create_client(action_result, "securityhub", param)):
            return action_result.get_status()

        findings_id = param["findings_id"]
        note_time = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        valid_findings_id, _, finding = self._validate_findings_id(findings_id, None, action_result)

        if not (valid_findings_id and finding):
            return action_result.get_status()

        overwrite = param.get("overwrite", False) or "Note" not in finding

        note = param["note"] + ("" if overwrite else ("\n\n" + finding["Note"]["Text"]))

        filters = {"Id": [{"Value": findings_id, "Comparison": AWSSECURITYHUB_EQUALS_CONSTS}]}
        note = note.replace("\\", "\\\\").replace('"', '\\"')
        note1 = {"Text": f"(Splunk SOAR - {note_time}) {note}", "UpdatedBy": "automation-splunk"}

        ret_val, response = self._make_boto_call(action_result, "update_findings", Filters=filters, Note=note1)

        if phantom.is_fail(ret_val):
            return action_result.get_status()

        action_result.add_data(response)

        summary = action_result.update_summary({})
        summary["add_note"] = "Success"
        return action_result.set_status(phantom.APP_SUCCESS, AWSSECURITYHUB_SUCC_ADD_NOTE)

    def handle_action(self, param):
        self.debug_print(f"action_id: {self.get_action_identifier()}")

        # Dictionary mapping each action with its corresponding actions
        action_mapping = {
            "test_connectivity": self._handle_test_connectivity,
            "on_poll": self._handle_on_poll,
            "get_findings": self._handle_get_findings,
            "get_related_findings": self._handle_get_related_findings,
            "archive_findings": self._handle_archive_findings,
            "unarchive_findings": self._handle_unarchive_findings,
            "add_note": self._handle_add_note,
        }

        action = self.get_action_identifier()
        action_execution_status = phantom.APP_SUCCESS

        if action in list(action_mapping.keys()):
            action_function = action_mapping[action]
            action_execution_status = action_function(param)

        return action_execution_status


if __name__ == "__main__":
    import argparse
    import sys

    import pudb

    pudb.set_trace()

    argparser = argparse.ArgumentParser()

    argparser.add_argument("input_test_json", help="Input Test JSON file")
    argparser.add_argument("-u", "--username", help="username", required=False)
    argparser.add_argument("-p", "--password", help="password", required=False)
    argparser.add_argument("-v", "--verify", action="store_true", help="verify", required=False, default=False)

    args = argparser.parse_args()
    session_id = None

    username = args.username
    password = args.password
    verify = args.verify

    if username is not None and password is None:
        # User specified a username but not a password, so ask
        import getpass

        password = getpass.getpass("Password: ")

    if username and password:
        try:
            login_url = BaseConnector._get_phantom_base_url() + "/login"
            print("Accessing the Login page")
            r = requests.get(login_url, verify=verify, timeout=AWSSECURITYHUB_DEFAULT_REQUEST_TIMEOUT)
            csrftoken = r.cookies["csrftoken"]

            data = dict()
            data["username"] = username
            data["password"] = password
            data["csrfmiddlewaretoken"] = csrftoken

            headers = dict()
            headers["Cookie"] = "csrftoken=" + csrftoken
            headers["Referer"] = login_url

            print("Logging into Platform to get the session id")
            r2 = requests.post(login_url, verify=verify, data=data, headers=headers, timeout=AWSSECURITYHUB_DEFAULT_REQUEST_TIMEOUT)
            session_id = r2.cookies["sessionid"]
        except Exception as e:
            print("Unable to get session id from the platfrom. Error: " + str(e))
            sys.exit(1)

    with open(args.input_test_json) as f:
        in_json = f.read()
        in_json = json.loads(in_json)
        print(json.dumps(in_json, indent=4))

        connector = AwsSecurityHubConnector()
        connector.print_progress_message = True

        if session_id is not None:
            in_json["user_session_token"] = session_id
            connector._set_csrf_info(csrftoken, headers["Referer"])

        ret_val = connector._handle_action(json.dumps(in_json), None)
        print(json.dumps(json.loads(ret_val), indent=4))

    sys.exit(0)
