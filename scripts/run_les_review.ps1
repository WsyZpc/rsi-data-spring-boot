param(
    [string]$TaskRoot = $env:PLE_TASK_ROOT,
    [string]$Uri = 'http://127.0.0.1:18080/api/engine/flow',
    [string]$ExpectedSchema = 'docx',
    [string]$ChecklistPath,
    [ValidateSet('les-mesh-resolution', 'fill-compaction-acceptance', 'landscape-sheet-revision', 'engineers-estimate-check', 'fire-test-validation-memo')]
    [string]$TaskId = 'les-mesh-resolution'
)

$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($TaskRoot)) { throw 'Pass -TaskRoot or set PLE_TASK_ROOT to the PLE data/tasks directory.' }
function ConvertFrom-ReviewJson([string]$Json) {
    try {
        if ($PSVersionTable.PSVersion.Major -le 5 -and $Json.Length -ge 2097152) {
            Add-Type -AssemblyName System.Web.Extensions
            $parser = New-Object System.Web.Script.Serialization.JavaScriptSerializer
            $parser.MaxJsonLength = $Json.Length
            return $parser.DeserializeObject($Json)
        }
        ConvertFrom-Json -InputObject $Json -ErrorAction Stop
    } catch {
        throw "Could not decode RSI JSON ($($Json.Length) characters; $($_.Exception.GetType().Name))."
    }
}
$task = Join-Path $TaskRoot $TaskId
$isFill = $TaskId -eq 'fill-compaction-acceptance'
$isLandscape = $TaskId -eq 'landscape-sheet-revision'
$isEstimate = $TaskId -eq 'engineers-estimate-check'
$isFire = $TaskId -eq 'fire-test-validation-memo'
$materials = if ($isLandscape -or $isFire) { 'environment/filesystem' } else { 'environment/files' }
$usesChecklist = $isFill -or $isLandscape
$taskDir = if ($usesChecklist) { $TaskId } else { "$TaskId/$materials" }
# Windows PowerShell 5.1 attaches provider metadata to strings returned by Get-Content.
$instruction = [IO.File]::ReadAllText((Join-Path $task 'instruction.md'), [Text.Encoding]::UTF8)
if ([string]::IsNullOrWhiteSpace($instruction)) { throw "The instruction for $TaskId is empty." }
if (-not (Test-Path -LiteralPath (Join-Path $task $materials) -PathType Container)) {
    throw "The task materials directory is missing for $TaskId."
}
if ($usesChecklist -or $isEstimate -or $isFire) {
    $schema = if ($ExpectedSchema.TrimStart().StartsWith('{')) {
        ConvertFrom-ReviewJson $ExpectedSchema
    } else {
        [pscustomobject]@{ format = $ExpectedSchema }
    }
    if ($isLandscape -and -not $schema.artifact_filename) {
        $schema | Add-Member -NotePropertyName artifact_filename -NotePropertyValue 'Memo_to_Callaway_L4_Revision.docx' -Force
    }
    if ($ChecklistPath) {
        $manual = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $ChecklistPath), [Text.Encoding]::UTF8)
        $checks = (ConvertFrom-ReviewJson $manual).required_checks
        if (-not $checks) { throw 'Checklist file must contain a nonempty required_checks array.' }
        $schema | Add-Member -NotePropertyName required_checks -NotePropertyValue @($checks) -Force
        $schema | Add-Member -NotePropertyName checklist_mode -NotePropertyValue 'manual' -Force
    }
    $ExpectedSchema = $schema | ConvertTo-Json -Depth 10 -Compress
} elseif ($ChecklistPath) {
    throw '-ChecklistPath is available for fill compaction, landscape, estimate and E119 validation reviews.'
}
$request = @{
    flowId = if ($isEstimate) {
        '@com.horsecoder.common.whuTalent.flowTesting.core/FLOW_PLE_ESTIMATE_REVIEW'
    } elseif ($isLandscape) {
        '@com.horsecoder.common.whuTalent.flowTesting.core/FLOW_PLE_LANDSCAPE_REVIEW'
    } elseif ($isFire) {
        '@com.horsecoder.common.whuTalent.flowTesting.core/FLOW_PLE_FIRE_VALIDATION_REVIEW'
    } else {
        '@com.horsecoder.common.whuTalent.flowTesting.core/FLOW_PLE_ENTITY_REVIEW'
    }
    params = @{
        task_dir = $taskDir
        instruction = $instruction
        expected_schema = $ExpectedSchema
    }
} | ConvertTo-Json -Depth 6
Write-Host ("Submitting {0} ({1} instruction characters). Waiting for the backend..." -f $TaskId, $instruction.Length)
try {
    $response = Invoke-RestMethod -Method Post -Uri $Uri -Body ([Text.Encoding]::UTF8.GetBytes($request)) -ContentType 'application/json; charset=utf-8'
} catch {
    $status = $_.Exception.Response.StatusCode
    if ($null -ne $status) { throw "$TaskId HTTP request failed (status $([int]$status)). See the IDEA console for this request." }
    throw "$TaskId HTTP request failed ($($_.Exception.GetType().Name)). See the IDEA console for this request."
}
if ($response -is [string]) { $response = ConvertFrom-ReviewJson $response }
if (-not $response.data.value.result) { throw 'RSI did not return a flow blackboard.' }
$board = ConvertFrom-ReviewJson $response.data.value.result
if ($isEstimate) {
    if (-not $board.trace_id -or (-not $board.reconciliation_result -and $board.route_status -ne 'TRANSPORT_PAUSED')) {
        throw 'The backend did not return the estimate review. Rebuild and restart AppTestStarter Windows.'
    }
} elseif ($isFire) {
    if (-not $board.trace_id -or -not $board.checklist_review) {
        throw 'The backend did not return the E119 validation review. Rebuild and restart AppTestStarter Windows.'
    }
} elseif (($usesChecklist -and -not $board.checklist_review) -or
    (-not $usesChecklist -and -not $board.entity_review_extensions)) {
    throw 'The backend responded with the previous flow. Rebuild and restart AppTestStarter Windows.'
}
$board
