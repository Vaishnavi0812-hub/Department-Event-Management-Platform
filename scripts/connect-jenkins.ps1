# Connects the Jenkins container to minikube's Docker network, at a fixed address.
# The address is fixed because Docker otherwise gives out the lowest free one: after a reboot Jenkins
# starts first and could take minikube's own address, and then minikube can't start.

$minikubeIp = docker inspect minikube --format '{{with index .NetworkSettings.Networks \"minikube\"}}{{.IPAddress}}{{end}}'
if (-not $minikubeIp) { Write-Warning "minikube is not running, so Jenkins can't be connected to it."; return }
$wanted = $minikubeIp -replace '\.\d+$', '.50'

$networks = docker inspect jenkins --format '{{json .NetworkSettings.Networks}}' | ConvertFrom-Json
if ($networks.minikube -and $networks.minikube.IPAMConfig.IPv4Address -eq $wanted) { return }
if ($networks.minikube) { docker network disconnect minikube jenkins }
docker network connect --ip $wanted minikube jenkins
if ($LASTEXITCODE -eq 0) { Write-Host "Connected the jenkins container to the minikube network at $wanted." }
