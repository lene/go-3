import sbt.Keys.libraryDependencies

val scala3Version = "3.10.0"
val circeVersion = "0.14.17"
val libgdxVersion = "1.14.2"
val http4sVersion = "1.0.0-M49"

ThisBuild / semanticdbEnabled := true
ThisBuild / semanticdbVersion := scalafixSemanticdb.revision
ThisBuild / scapegoatVersion := "3.4.1"
// OptionGet is already covered by WartRemover's OptionPartial (0 violations in our code).
// Disabled here because sbt-scapegoat's own source (Literals.scala) triggers a false positive.
ThisBuild / scapegoatDisabledInspections := Seq("OptionGet")

/** The settings of every project: version, compiler options, WartRemover and the test libraries. */
lazy val commonSettings = Seq(
    version := "0.7.115",
    scalaVersion := scala3Version,

    scalacOptions ++= Seq("-deprecation", "-explain", "-feature", "-Wunused:all"),

    // WartRemover configuration
    // Exclude IterableOps (head/tail/last) - all usages are protected by preconditions
    // Exclude Throw from warnings since it is promoted to an error below
    wartremoverWarnings ++= Warts.unsafe.filterNot(w =>
      w == Wart.IterableOps || w.toString.contains("IterableOps") || w == Wart.Throw
    ),
    // Wart.Throw is a build error: the few library-interop throws (Scallop onError) are each
    // annotated with @SuppressWarnings(Array("org.wartremover.warts.Throw"))
    wartremoverErrors += Wart.Throw,

    // JUnit
    libraryDependencies ++= Seq(
          "com.github.sbt.junit" % "jupiter-interface" % JupiterKeys.jupiterVersion.value % Test
    ),
    // ScalaTest
    libraryDependencies += "org.scalatest" %% "scalatest" % "3.2.20" % "test",
    Test / logBuffered := false,
    // the suites share global state: TestGames expires the games of every other suite
    Test / parallelExecution := false,
    // the packages (the server's, the engine's stage) need the jars, not their API documentation
    Compile / packageDoc / publishArtifact := false,
)

lazy val root = project
  .in(file("."))
  .enablePlugins(JavaAppPackaging)
  // test, compile and the format check cover the engine; the Lambda jar and the server package
  // are built from root alone, so the inference library stays out of them
  .aggregate(LocalProject("engine"))
  .settings(commonSettings)
  .settings(
    name := "go-3d",
    maintainer := "lene.preuss@gmail.com",
    assembly / aggregate := false,
    Universal / packageBin / aggregate := false,

    // Parallel collections
    libraryDependencies += "org.scala-lang.modules" %% "scala-parallel-collections" % "1.3.0",
    // Logging
    libraryDependencies += "com.typesafe.scala-logging" %% "scala-logging" % "3.9.6",
    libraryDependencies += "ch.qos.logback" % "logback-classic" % "1.6.8",
    // Rendering-only classes need an OpenGL context and cannot run in unit tests; keep testable
    // logic out of them (e.g. in ReplayState) so that it is measured.
    // Scala 3 matches these patterns against the source path with ".scala" removed.
    coverageExcludedFiles := Seq(
      "GobanDisplay", "GeometryBuilder", "Go3DInputController", "GDXResources", "ParticleMarker"
    ).map(name => s".*/go3d/client/gdx/$name").mkString(";"),
    // Scallop command line parser
    libraryDependencies += "org.rogach" %% "scallop" % "6.0.1",
    // requests
    libraryDependencies += "com.lihaoyi" %% "requests" % "0.9.3",
    libraryDependencies ++= Seq(
        "org.http4s" %% "http4s-ember-client" % http4sVersion,
        "org.http4s" %% "http4s-ember-server" % http4sVersion,
        "org.http4s" %% "http4s-dsl"          % http4sVersion,
        "org.http4s" %% "http4s-circe"        % http4sVersion,
    ),
    // log4cats for http4s logging
    libraryDependencies ++= Seq(
        "org.typelevel" %% "log4cats-core"  % "2.8.0",
        "org.typelevel" %% "log4cats-slf4j" % "2.8.0",
    ),
    // circe
    libraryDependencies ++= Seq(
        "io.circe" %% "circe-core",
        "io.circe" %% "circe-generic",
        "io.circe" %% "circe-parser"
    ).map(_ % circeVersion),
    // AWS SDK v2 (DynamoDB + S3, used for Lambda migration phases 3+)
    libraryDependencies ++= Seq(
        "software.amazon.awssdk" % "dynamodb"             % "2.59.5",
        "software.amazon.awssdk" % "s3"                   % "2.59.5",
        "software.amazon.awssdk" % "url-connection-client" % "2.59.5",
    ),
    // AWS Lambda Java SDK (for LambdaHandler)
    libraryDependencies ++= Seq(
        "com.amazonaws" % "aws-lambda-java-core"   % "1.4.1",
        "com.amazonaws" % "aws-lambda-java-events" % "3.16.1",
    ),
    // Fat JAR for Lambda deployment
    assembly / assemblyJarName := s"go-3d-lambda-${version.value}.jar",
    assembly / assemblyMergeStrategy := {
      case PathList("META-INF", "services", _*) => MergeStrategy.concat
      case PathList("META-INF", _*)             => MergeStrategy.discard
      case "reference.conf"                     => MergeStrategy.concat
      case _                                    => MergeStrategy.first
    },

    // libGDX
    libraryDependencies ++= Seq(
        "com.badlogicgames.gdx" % "gdx" % libgdxVersion,
        "com.guardsquare" % "proguard-base" % "7.10.0" % "provided",
        "com.badlogicgames.gdx" % "gdx-backend-lwjgl3" % libgdxVersion,
        "com.badlogicgames.gdx" % "gdx-platform" % libgdxVersion classifier "natives-desktop",
    )

  )

/** The AlphaZero engine: loads a model generation with ONNX Runtime and searches with it. The
  * root project never depends on it, so ONNX Runtime and its native libraries stay out of the
  * Lambda jar.
  */
lazy val engine = project
  .in(file("engine"))
  // `engine/stage` builds the launcher engine/target/universal/stage/bin/go-3d-engine, with which
  // the promotion loop's --engine runs each step's main without sbt:
  // `go-3d-engine -main go3d.engine.SelfPlay -- <arguments>`
  .enablePlugins(JavaAppPackaging)
  .dependsOn(root)
  .settings(commonSettings)
  .settings(
    name := "go-3d-engine",
    maintainer := "lene.preuss@gmail.com",
    Compile / mainClass := Some("go3d.engine.SelfPlay"),
    // the launcher's JVMs load ONNX Runtime's native library, as the forked test JVM below does
    bashScriptExtraDefines += """addJava "--enable-native-access=ALL-UNNAMED"""",
    // the GPU build (CUDA 13, cuDNN 9): self-play runs on CUDA when its provider loads, play and
    // the tests on the CPU provider that the GPU build also has
    libraryDependencies += "com.microsoft.onnxruntime" % "onnxruntime_gpu" % "1.32.0",
    // Try's sequence in SelfPlay; the version that http4s brings in through the root project
    libraryDependencies += "org.typelevel" %% "cats-core" % "2.13.0",
    // ONNX Runtime loads a native library, which a JVM can load only once: a forked test JVM
    // keeps it out of sbt's own JVM, so that tests can run again in the same sbt session
    Test / fork := true,
    Test / javaOptions += "--enable-native-access=ALL-UNNAMED",
  )
