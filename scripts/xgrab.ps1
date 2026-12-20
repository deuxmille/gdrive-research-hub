$rawArgs = @($args)
$repoRoot = Split-Path -Parent $PSScriptRoot

if ($rawArgs.Count -eq 0) {
    & uv --project $repoRoot run grh grab --help
    exit $LASTEXITCODE
}

$forward = @("--project", $repoRoot, "run", "grh", "grab", $rawArgs[0])
if ($rawArgs.Count -ge 2) {
    if ($rawArgs[1] -notlike "-*") {
        $forward += @("--note", $rawArgs[1])
        if ($rawArgs.Count -gt 2) {
            $forward += $rawArgs[2..($rawArgs.Count - 1)]
        }
    } else {
        $forward += $rawArgs[1..($rawArgs.Count - 1)]
    }
}

& uv @forward
exit $LASTEXITCODE
