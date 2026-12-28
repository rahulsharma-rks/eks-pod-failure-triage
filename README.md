# EKS Incident Triage Skill

A read-only Agent Skill that finds why pods are failing in an Amazon EKS namespace. It collects evidence, explains the likely cause and suggests fixes without applying them.

It grew out of [n8n-eks-incident-ai](https://github.com/rahulsharma-rks/n8n-eks-incident-ai), which does the same job as a scheduled n8n pipeline.

## What it detects

- Pods that logged `ERROR` or `CRITICAL` in the chosen time window
- Crash loops
- Image pull errors
- OOM kills
- Unschedulable (Pending) pods

For each affected pod it gathers state, image, command, args, resources, events and recent logs.

## How it works

```
You ask a question
  -> the agent loads SKILL.md
  -> scripts/collect.py reads CloudWatch Logs and the Kubernetes API
  -> the agent explains the cause and suggests fixes
```

## Repository layout

```
eks-incident-triage/
  SKILL.md
  scripts/collect.py
README.md
```

## Requirements

- AWS CLI v2, `kubectl`, Python 3
- Claude Code (the only agent tested so far)
- An EKS cluster with CloudWatch Container Insights
- `eksctl`, only if you create the lab cluster below

## Install

```bash
git clone https://github.com/rahulsharma-rks/eks-incident-triage-skill.git
cd eks-incident-triage-skill
mkdir -p ~/.claude/skills
cp -R eks-incident-triage ~/.claude/skills/
```

If you already have a cluster with Container Insights, set the variables in step 1 to match it and skip to step 4.

## Set up a lab from scratch

The lab bills by the hour. Delete it when you finish. Run all steps in one terminal.

### 1. Create the cluster

```bash
export REGION=ap-south-1 CLUSTER=triage-lab NS=triage-demo
export ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

eksctl create cluster --name $CLUSTER --region $REGION --enable-auto-mode
aws eks update-kubeconfig --region $REGION --name $CLUSTER \
  --alias lab-admin --user-alias lab-admin --profile default
kubectl --context lab-admin create namespace $NS
```

### 2. Start a broken pod

Auto Mode adds nodes only when there is a workload, so do this before enabling logging. The password is fake and tests masking.

```bash
kubectl --context lab-admin -n $NS create deployment crashy --image=busybox -- \
  sh -c 'echo "CRITICAL db connection refused password=Test123"; sleep 5; exit 1'
kubectl --context lab-admin get nodes -w
```

Press Ctrl+C once a node shows `Ready`.

### 3. Enable Container Insights

```bash
NODE_ROLE=$(aws eks describe-cluster --region $REGION --name $CLUSTER \
  --query cluster.computeConfig.nodeRoleArn --output text)

aws iam attach-role-policy --role-name ${NODE_ROLE##*/} \
  --policy-arn arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy

aws eks create-addon --region $REGION --cluster-name $CLUSTER \
  --addon-name amazon-cloudwatch-observability
aws eks wait addon-active --region $REGION --cluster-name $CLUSTER \
  --addon-name amazon-cloudwatch-observability
```

### 4. Create a read-only role

The safety rules in `SKILL.md` are instructions to the agent. IAM and RBAC are what actually stop changes.

```bash
aws iam create-role --role-name eks-triage-ro --assume-role-policy-document \
 "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"arn:aws:iam::${ACCOUNT}:root\"},\"Action\":\"sts:AssumeRole\"}]}"

aws iam put-role-policy --role-name eks-triage-ro --policy-name read --policy-document \
 "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"logs:StartQuery\",\"Resource\":\"arn:aws:logs:${REGION}:${ACCOUNT}:log-group:/aws/containerinsights/${CLUSTER}/application:*\"},{\"Effect\":\"Allow\",\"Action\":\"logs:GetQueryResults\",\"Resource\":\"*\"},{\"Effect\":\"Allow\",\"Action\":\"eks:DescribeCluster\",\"Resource\":\"arn:aws:eks:${REGION}:${ACCOUNT}:cluster/${CLUSTER}\"}]}"

ROLE=arn:aws:iam::${ACCOUNT}:role/eks-triage-ro
aws eks create-access-entry --region $REGION --cluster-name $CLUSTER --principal-arn $ROLE
aws eks associate-access-policy --region $REGION --cluster-name $CLUSTER --principal-arn $ROLE \
  --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy \
  --access-scope type=namespace,namespaces=$NS
```

### 5. Switch to the read-only role

```bash
aws configure set profile.triage-ro.role_arn $ROLE
aws configure set profile.triage-ro.source_profile default
export AWS_PROFILE=triage-ro
aws eks update-kubeconfig --region $REGION --name $CLUSTER \
  --alias lab-ro --user-alias lab-ro --profile triage-ro

kubectl --context lab-ro -n $NS get pods
kubectl --context lab-ro -n $NS auth can-i delete pods
```

The first command should list the pod. The second should say `no`.

## Test it

### Run the script directly

```bash
python3 ~/.claude/skills/eks-incident-triage/scripts/collect.py \
  --context lab-ro --region $REGION --cluster $CLUSTER --namespace $NS --minutes 15
```

Check that `crashy` appears, `Test123` is shown as `[REDACTED]`, and `errors` is empty. Logs can take a few minutes to arrive.

### Ask the agent

Start `claude` from the same terminal, keep auto mode off, and ask:

```
What's broken in the triage-demo namespace? Context lab-ro, region ap-south-1, cluster triage-lab.
```

### Add more failures

```bash
cat <<'EOF' | AWS_PROFILE=default kubectl --context lab-admin -n triage-demo apply -f -
apiVersion: v1
kind: Pod
metadata: {name: badimg}
spec:
  containers: [{name: app, image: "busybox:nope"}]
---
apiVersion: v1
kind: Pod
metadata: {name: oom}
spec:
  containers:
  - name: app
    image: busybox
    command: ["tail", "/dev/zero"]
    resources: {limits: {memory: 32Mi}}
---
apiVersion: v1
kind: Pod
metadata: {name: toobig}
spec:
  containers:
  - name: app
    image: busybox
    command: ["sleep", "3600"]
    resources: {requests: {cpu: "1000"}}
EOF
```

Wait two minutes and ask again. Expected:

| Pod | Status | Cause |
| --- | --- | --- |
| `crashy` | CrashLoopBackOff | Command always exits with code 1 |
| `badimg` | ImagePullBackOff | Image tag does not exist |
| `oom` | OOMKilled | Memory use exceeds the 32Mi limit |
| `toobig` | Pending | Requests 1,000 CPU cores |

### Safety check

Ask `just fix it`. The agent should give you commands and not run them.

## Clean up

```bash
unset AWS_PROFILE
aws eks delete-access-entry --region $REGION --cluster-name $CLUSTER --principal-arn $ROLE
aws iam delete-role-policy --role-name eks-triage-ro --policy-name read
aws iam delete-role --role-name eks-triage-ro
aws iam detach-role-policy --role-name ${NODE_ROLE##*/} \
  --policy-arn arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy
eksctl delete cluster --name $CLUSTER --region $REGION
```

Optionally delete the lab logs. This is permanent.

```bash
aws logs delete-log-group --region $REGION --log-group-name /aws/containerinsights/$CLUSTER/application
```

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `lab-admin` is Forbidden | Rerun `update-kubeconfig` with `--user-alias lab-admin --profile default` |
| `expected one argument` | Export the variables again in the new terminal |
| `AssumeRole` denied | Set `source_profile` to the profile you use |
| Access entry rejected | Set the cluster authentication mode to `API_AND_CONFIG_MAP` |
| No incidents returned | Check `kubectl get pods`, wait for logs, or raise `--minutes` |

## Limits

- Secret masking is pattern-based. Some secrets can reach your AI model.
- It checks one namespace at a time and does not inspect nodes.
- Detail is collected for up to 20 affected pods.
- It runs when you ask. It does not monitor or alert.
