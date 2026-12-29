# Plain-JVM tests of the palette maths, scripts, parser and effects (no Android needed).
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$jdk  = 'C:\Program Files\Eclipse Adoptium\jdk-17.0.20.101-hotspot\bin'
$out  = "$here\build\test"
Remove-Item $out -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $out | Out-Null
$srcs = @("$here\src\id\jaylabb\ambient\Amb.java", "$here\src\id\jaylabb\ambient\Guard.java", "$here\src\id\jaylabb\ambient\Effects.java",
          "$here\test\id\jaylabb\ambient\AmbTest.java")
& "$jdk\javac.exe" -encoding UTF-8 -d $out @srcs
if ($LASTEXITCODE) { throw 'javac failed' }
& "$jdk\java.exe" -cp $out id.jaylabb.ambient.AmbTest
exit $LASTEXITCODE
