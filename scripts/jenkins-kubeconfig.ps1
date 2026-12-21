# Writes a kubeconfig that lets the Jenkins container talk to minikube, and connects the
# Jenkins container to minikube's Docker network.
#
# Your normal kubeconfig points at https://127.0.0.1:<port>, which only works on the host. Jenkins
# runs in a container on minikube's Docker network, so it must use minikube's own address instead
# (https://<minikube ip>:8443, which minikube's certificate is valid for).
#
# Usage (PowerShell, minikube running):  .\scripts\jenkins-kubeconfig.ps1
# Then upload the file to Jenkins as a "Secret file" credential with ID: kubeconfig-minikube
# The file holds cluster admin keys: don't commit it or share it.

$ErrorActionPreference = "Stop"
$out = Join-Path $env:USERPROFILE "jenkins-kubeconfig.yaml"

$ip = (minikube ip).Trim()
if (-not $ip) { throw "minikube is not running. Start it with: minikube start --driver=docker" }

$config = kubectl config view --flatten --minify --context minikube
if ($LASTEXITCODE -ne 0) { throw "No 'minikube' context in your kubeconfig." }

$config = $config -replace 'server: https://[^\s]+', "server: https://${ip}:8443"
[System.IO.File]::WriteAllLines($out, $config)

# Put the Jenkins container on minikube's network so it can reach https://<minikube ip>:8443.
docker inspect jenkins 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "No 'jenkins' container yet. Start it, then run this script again to connect it to minikube."
} else {
    & "$PSScriptRoot\connect-jenkins.ps1"
}

Write-Host "Wrote $out (API server https://${ip}:8443)"
Write-Host "Upload it in Jenkins: Manage Jenkins > Credentials > Global > Add > Secret file, ID = kubeconfig-minikube"
