#!/usr/bin/env bash
set -euo pipefail

# Provision the least-privilege identity used by deploy.yml's status-only job.
# This is safe to rerun; it only adds the three bindings listed below.
project_id="london-developer-cash"
project_number="963385255800"
region="europe-west2"
service="london-developer-cash"
service_account="github-refresh-status@${project_id}.iam.gserviceaccount.com"
repository="ronit-bhattacharyya/london-ifs-tracker"
principal_set="principalSet://iam.googleapis.com/projects/${project_number}/locations/global/workloadIdentityPools/github-actions/attribute.repository_ref/${repository}:refs/heads/main"

if ! gcloud iam service-accounts describe "${service_account}" --project="${project_id}" >/dev/null 2>&1; then
  gcloud iam service-accounts create github-refresh-status \
    --project="${project_id}" \
    --display-name="GitHub scheduled refresh status updater"
fi

gcloud iam service-accounts add-iam-policy-binding "${service_account}" \
  --project="${project_id}" \
  --member="${principal_set}" \
  --role="roles/iam.workloadIdentityUser" \
  --quiet

gcloud run services add-iam-policy-binding "${service}" \
  --project="${project_id}" \
  --region="${region}" \
  --member="serviceAccount:${service_account}" \
  --role="roles/run.developer" \
  --quiet

gcloud projects add-iam-policy-binding "${project_id}" \
  --member="serviceAccount:${service_account}" \
  --role="roles/serviceusage.serviceUsageConsumer" \
  --quiet

gh variable set GCP_REFRESH_STATUS_SA \
  --repo "${repository}" \
  --body "${service_account}"
