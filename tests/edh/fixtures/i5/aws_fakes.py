"""In-memory stand-ins for the boto3 clients used by `pai edh image` and `pai edh admin stack` (tests only).

Every call is recorded in ``session.calls`` as ``(service, operation, kwargs)``. Errors are real botocore
``ClientError`` objects, so the code under test sees the same shapes as with AWS.
"""

from __future__ import annotations

import copy
import json

from botocore.exceptions import ClientError

ACCOUNT = "111122223333"
REGION = "us-east-2"
UBUNTU_PARAMETER = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
BASE_AMI = "ami-1aaaaaaaaaaaaaaa1"

MUTATING = {
    "create_security_group", "revoke_security_group_egress", "authorize_security_group_egress", "run_instances",
    "stop_instances", "create_image", "terminate_instances", "delete_security_group", "put_parameter",
    "send_command", "create_role", "attach_role_policy", "put_role_policy", "create_instance_profile",
    "add_role_to_instance_profile", "create_log_group", "put_retention_policy",
}


def client_error(code, message="", operation="Operation"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def pai_image(ami_id, *, recipe_version="2026.12.1", driver="595.58.03", validated=False, public=False,
              state="available", stack="pai-isaacsim6", created="2026-12-17T10:00:00.000Z", protected=True,
              name=None, arch="x86_64", tags=None):
    image_tags = {
        "Name": name or f"{stack}-{recipe_version}", "pai:stack": stack, "pai:recipe-version": recipe_version,
        "pai:isaac-sim": "6.2.0.0", "pai:isaac-lab": "v3.0.0", "pai:driver": driver,
        "pai:validated": "true" if validated else "false", "pai:bake-command-id": f"cmd-{ami_id[-4:]}",
    }
    if protected:
        image_tags["pai:protected"] = "true"
    if tags is not None:
        image_tags = tags
    return {
        "ImageId": ami_id, "Name": name or f"{stack}-{recipe_version}-{ami_id[-4:]}", "State": state,
        "Architecture": arch, "CreationDate": created, "Public": public, "RootDeviceName": "/dev/sda1",
        "OwnerId": ACCOUNT,
        "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": "snap-0aaaaaaaaaaaaaaa1",
                                                                   "VolumeSize": 200, "Encrypted": True}}],
        "Tags": [{"Key": k, "Value": v} for k, v in image_tags.items()],
    }


def ubuntu_image(ami_id=BASE_AMI):
    return {"ImageId": ami_id, "Name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20261201",
            "State": "available", "Architecture": "x86_64", "RootDeviceName": "/dev/sda1", "Public": True,
            "CreationDate": "2026-12-01T00:00:00.000Z", "Tags": []}


INSTANCE_TYPES = {
    "g6e.2xlarge": (1, "NVIDIA"), "g6e.4xlarge": (1, "NVIDIA"), "g6e.8xlarge": (1, "NVIDIA"),
    "g6e.12xlarge": (4, "NVIDIA"), "g6.4xlarge": (1, "NVIDIA"), "g6.8xlarge": (1, "NVIDIA"),
    "g7.8xlarge": (1, "NVIDIA"), "m7i.xlarge": (0, None),
}


class FakeSession:
    def __init__(self, region=REGION):
        self.region_name = region
        self.calls = []
        self.parameters = {}          # name -> {"Value": str, "Tags": list}
        self.images = {}              # ami -> DescribeImages item
        self.subnets = {"subnet-1bbbbbbbbbbbbbbb1": {"SubnetId": "subnet-1bbbbbbbbbbbbbbb1", "VpcId": "vpc-1ccccccccccccccc1",
                                                     "AvailabilityZone": "us-east-2a"}}
        self.route_tables = [{"Associations": [{"SubnetId": "subnet-1bbbbbbbbbbbbbbb1"}],
                              "Routes": [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"},
                                         {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0ddddddddddddddd1",
                                          "State": "active"}]}]
        self.security_groups = {}
        self.instance_profiles = {"physical-ai-edh-image-builder": {"Roles": [{"RoleName": "physical-ai-edh-image-builder"}]}}
        self.log_groups = set()
        self.log_events = []
        self.instance_types = dict(INSTANCE_TYPES)
        self.offered = {("us-east-2a", t) for t in INSTANCE_TYPES}
        self.instances = {}
        self.command_status = ["InProgress", "Success"]   # statuses of the recipe command, in order
        self.manifest = {"schema": "pai.image-manifest/v1", "recipe_version": "2026.12.1",
                         "isaac_sim": {"version": "6.2.0.0"}, "nvidia": {"driver_version": "595.58.03"},
                         "os": {"kernel": "6.17.0-1010-aws"}}
        self.denied = set()           # operation names that answer AccessDenied
        self.commands = []
        self._ids = 0

    def new_id(self, prefix):
        self._ids += 1
        return f"{prefix}-0{self._ids:016x}"

    def record(self, service, operation, kwargs):
        self.calls.append((service, operation, copy.deepcopy(kwargs)))
        if operation in self.denied:
            raise client_error("AccessDeniedException" if service == "ssm" else "AccessDenied",
                               f"not authorized to perform {operation}", operation)

    def mutations(self):
        return [(s, o) for s, o, _ in self.calls if o in MUTATING]

    def ops(self, operation):
        return [k for _, o, k in self.calls if o == operation]

    def client(self, name):
        return {"ec2": FakeEc2, "ssm": FakeSsm, "iam": FakeIam, "logs": FakeLogs, "sts": FakeSts}[name](self)


class _Client:
    service = ""

    def __init__(self, session):
        self.s = session

    def _r(self, operation, kwargs):
        self.s.record(self.service, operation, kwargs)


class FakeSts(_Client):
    service = "sts"

    def get_caller_identity(self, **kw):
        self._r("get_caller_identity", kw)
        return {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/Operator/session", "UserId": "AROAEXAMPLE"}


class _Waiter:
    def __init__(self, session, name):
        self.s, self.name = session, name

    def wait(self, **kw):
        self.s.record("ec2", f"wait_{self.name}", kw)


class FakeEc2(_Client):
    service = "ec2"

    def describe_subnets(self, SubnetIds):
        self._r("describe_subnets", {"SubnetIds": SubnetIds})
        return {"Subnets": [self.s.subnets[i] for i in SubnetIds if i in self.s.subnets]}

    def describe_route_tables(self, Filters):
        self._r("describe_route_tables", {"Filters": Filters})
        values = {f["Name"]: f["Values"] for f in Filters}
        if "association.subnet-id" in values:
            wanted = values["association.subnet-id"][0]
            return {"RouteTables": [t for t in self.s.route_tables
                                    if any(a.get("SubnetId") == wanted for a in t.get("Associations", []))]}
        return {"RouteTables": [t for t in self.s.route_tables
                                if any(a.get("Main") for a in t.get("Associations", []))]}

    def describe_security_groups(self, GroupIds):
        self._r("describe_security_groups", {"GroupIds": GroupIds})
        return {"SecurityGroups": [self.s.security_groups[g] for g in GroupIds if g in self.s.security_groups]}

    def describe_instance_types(self, InstanceTypes):
        self._r("describe_instance_types", {"InstanceTypes": InstanceTypes})
        items = []
        for itype in InstanceTypes:
            if itype not in self.s.instance_types:
                continue
            count, maker = self.s.instance_types[itype]
            item = {"InstanceType": itype, "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}
            if count:
                item["GpuInfo"] = {"Gpus": [{"Name": "GPU", "Manufacturer": maker, "Count": count}]}
            items.append(item)
        return {"InstanceTypes": items}

    def describe_instance_type_offerings(self, LocationType, Filters):
        self._r("describe_instance_type_offerings", {"LocationType": LocationType, "Filters": Filters})
        values = {f["Name"]: f["Values"][0] for f in Filters}
        if (values["location"], values["instance-type"]) in self.s.offered:
            return {"InstanceTypeOfferings": [{"InstanceType": values["instance-type"], "Location": values["location"]}]}
        return {"InstanceTypeOfferings": []}

    def describe_images(self, ImageIds=None, Owners=None, Filters=None, NextToken=None):
        self._r("describe_images", {"ImageIds": ImageIds, "Owners": Owners, "Filters": Filters})
        if ImageIds:
            missing = [i for i in ImageIds if i not in self.s.images]
            if missing:
                raise client_error("InvalidAMIID.NotFound", f"The image id '[{missing[0]}]' does not exist",
                                   "DescribeImages")
            return {"Images": [copy.deepcopy(self.s.images[i]) for i in ImageIds]}
        images = []
        for image in self.s.images.values():
            tags = {t["Key"]: t["Value"] for t in image.get("Tags", [])}
            ok = True
            for flt in Filters or []:
                if flt["Name"] == "tag-key":
                    ok = ok and any(k in tags for k in flt["Values"])
                elif flt["Name"].startswith("tag:"):
                    ok = ok and tags.get(flt["Name"][4:]) in flt["Values"]
            if ok and image.get("OwnerId") == ACCOUNT:
                images.append(copy.deepcopy(image))
        return {"Images": images}

    def create_security_group(self, GroupName, VpcId, Description, TagSpecifications):
        self._r("create_security_group", {"GroupName": GroupName, "VpcId": VpcId, "Description": Description,
                                          "TagSpecifications": TagSpecifications})
        group_id = self.s.new_id("sg")
        self.s.security_groups[group_id] = {"GroupId": group_id, "VpcId": VpcId, "IpPermissions": []}
        return {"GroupId": group_id}

    def revoke_security_group_egress(self, **kw):
        self._r("revoke_security_group_egress", kw)

    def authorize_security_group_egress(self, **kw):
        self._r("authorize_security_group_egress", kw)

    def run_instances(self, **kw):
        self._r("run_instances", kw)
        instance_id = self.s.new_id("i")
        self.s.instances[instance_id] = "running"
        return {"Instances": [{"InstanceId": instance_id}]}

    def get_waiter(self, name):
        return _Waiter(self.s, name)

    def stop_instances(self, InstanceIds):
        self._r("stop_instances", {"InstanceIds": InstanceIds})
        self.s.instances[InstanceIds[0]] = "stopped"

    def create_image(self, **kw):
        self._r("create_image", kw)
        return {"ImageId": "ami-1eeeeeeeeeeeeeee1"}

    def terminate_instances(self, InstanceIds):
        self._r("terminate_instances", {"InstanceIds": InstanceIds})
        self.s.instances[InstanceIds[0]] = "terminated"

    def delete_security_group(self, GroupId):
        self._r("delete_security_group", {"GroupId": GroupId})
        self.s.security_groups.pop(GroupId, None)

    def describe_instances(self, Filters):
        self._r("describe_instances", {"Filters": Filters})
        return {"Reservations": [{"Instances": [
            {"InstanceId": i, "State": {"Name": state}, "InstanceType": "g6e.4xlarge", "LaunchTime": "2026-12-17T10:00:00Z",
             "Tags": [{"Key": "pai:bake-run", "Value": "pai-isaacsim6-run"}]}
            for i, state in self.s.instances.items() if state != "terminated"]}]}


class FakeSsm(_Client):
    service = "ssm"

    def get_parameter(self, Name, WithDecryption=False):
        self._r("get_parameter", {"Name": Name})
        if Name not in self.s.parameters:
            raise client_error("ParameterNotFound", Name, "GetParameter")
        return {"Parameter": {"Name": Name, "Value": self.s.parameters[Name]["Value"]}}

    def put_parameter(self, Name, Value, Type, Overwrite=False, Tags=None, **kw):
        self._r("put_parameter", {"Name": Name, "Value": Value, "Type": Type, "Overwrite": Overwrite, "Tags": Tags, **kw})
        if Name in self.s.parameters and not Overwrite:
            raise client_error("ParameterAlreadyExists", Name, "PutParameter")
        if Tags is not None and Overwrite:
            raise client_error("ValidationException", "Tags and Overwrite cannot be used together", "PutParameter")
        tags = Tags if Tags is not None else self.s.parameters.get(Name, {}).get("Tags")
        self.s.parameters[Name] = {"Value": Value, "Tags": tags}
        return {"Version": 1}

    def get_parameters_by_path(self, Path, Recursive=False, NextToken=None):
        self._r("get_parameters_by_path", {"Path": Path})
        prefix = Path.rstrip("/") + "/"
        return {"Parameters": [{"Name": n, "Value": p["Value"]} for n, p in sorted(self.s.parameters.items())
                               if n.startswith(prefix) and (Recursive or "/" not in n[len(prefix):])]}

    def describe_instance_information(self, Filters):
        self._r("describe_instance_information", {"Filters": Filters})
        return {"InstanceInformationList": [{"InstanceId": Filters[0]["Values"][0], "PingStatus": "Online"}]}

    def send_command(self, **kw):
        self._r("send_command", kw)
        command_id = f"0000000{len(self.s.commands) + 1}-aaaa-bbbb-cccc-dddddddddddd"
        self.s.commands.append({"id": command_id, "kw": kw, "polls": 0})
        return {"Command": {"CommandId": command_id}}

    def get_command_invocation(self, CommandId, InstanceId):
        self._r("get_command_invocation", {"CommandId": CommandId, "InstanceId": InstanceId})
        command = next(c for c in self.s.commands if c["id"] == CommandId)
        if "cat /etc/pai/image-manifest.json" in command["kw"]["Parameters"]["commands"]:
            return {"Status": "Success", "StandardOutputContent": json.dumps(self.s.manifest)}
        statuses = self.s.command_status
        status = statuses[min(command["polls"], len(statuses) - 1)]
        command["polls"] += 1
        out = "step preflight: ok\n" if status == "Success" else "step nvidia-driver: FAILED (exit 1)\n"
        return {"Status": status, "StandardOutputContent": out}


class FakeIam(_Client):
    service = "iam"

    def get_instance_profile(self, InstanceProfileName):
        self._r("get_instance_profile", {"InstanceProfileName": InstanceProfileName})
        if InstanceProfileName not in self.s.instance_profiles:
            raise client_error("NoSuchEntity", "Instance Profile not found", "GetInstanceProfile")
        return {"InstanceProfile": {"InstanceProfileName": InstanceProfileName,
                                    **self.s.instance_profiles[InstanceProfileName]}}

    def create_role(self, **kw):
        self._r("create_role", kw)

    def attach_role_policy(self, **kw):
        self._r("attach_role_policy", kw)

    def put_role_policy(self, **kw):
        self._r("put_role_policy", kw)

    def create_instance_profile(self, **kw):
        self._r("create_instance_profile", kw)
        self.s.instance_profiles[kw["InstanceProfileName"]] = {"Roles": []}

    def add_role_to_instance_profile(self, **kw):
        self._r("add_role_to_instance_profile", kw)


class FakeLogs(_Client):
    service = "logs"

    def describe_log_groups(self, logGroupNamePrefix):
        self._r("describe_log_groups", {"logGroupNamePrefix": logGroupNamePrefix})
        return {"logGroups": [{"logGroupName": g} for g in sorted(self.s.log_groups) if g.startswith(logGroupNamePrefix)]}

    def create_log_group(self, **kw):
        self._r("create_log_group", kw)
        self.s.log_groups.add(kw["logGroupName"])

    def put_retention_policy(self, **kw):
        self._r("put_retention_policy", kw)

    def filter_log_events(self, **kw):
        self._r("filter_log_events", kw)
        return {"events": [e for e in self.s.log_events if e["stream"].startswith(kw["logStreamNamePrefix"])]}
