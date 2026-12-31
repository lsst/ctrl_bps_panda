# This file is part of ctrl_bps_panda.
#
# Developed for the LSST Data Management System.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This software is dual licensed under the GNU General Public License and also
# under a 3-clause BSD license. Recipients may choose which of these licenses
# to use; please see the files gpl-3.0.txt and/or bsd_license.txt,
# respectively.  If you choose the GPL option then the following text applies
# (but note that there is still no warranty even if you opt for BSD instead):
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Unit tests for ctrl_bps_panda utilities."""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from idds.workflowv2.workflow import Workflow as IDDS_client_workflow

from lsst.ctrl.bps import BpsConfig, GenericWorkflow, GenericWorkflowExec, GenericWorkflowJob
from lsst.ctrl.bps.panda.edgenode.cmd_line_decoder import replace_environment_vars
from lsst.ctrl.bps.panda.utils import (
    _make_pseudo_filename,
    _resolve_distribution_endpoint,
    add_idds_work,
    copy_files_for_distribution,
)
from lsst.resources import ResourcePath


class TestPandaUtils(unittest.TestCase):
    """Simple test of utilities."""

    def testResolveDistributionEndpoint(self):
        cases = [
            ({"LSST_SHARED_SCRATCH_DIR": "/scratch"}, "/scratch/payload"),
            ({"LSST_SHARED_SCRATCH_DIR": ""}, "/payload"),
        ]
        for env, expected in cases:
            for placeholder in ("${LSST_SHARED_SCRATCH_DIR}", "$LSST_SHARED_SCRATCH_DIR"):
                with self.subTest(env=env, placeholder=placeholder):
                    with patch.dict(os.environ, env, clear=True):
                        self.assertEqual(
                            _resolve_distribution_endpoint(placeholder + "/payload"),
                            expected,
                        )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_resolve_distribution_endpoint("/custom"), "/custom")
            self.assertIsNone(_resolve_distribution_endpoint(None))
        for env in ({}, {"LSST_RUN_TEMP_SPACE": "/old"}):
            for placeholder in ("${LSST_SHARED_SCRATCH_DIR}", "$LSST_SHARED_SCRATCH_DIR"):
                with self.subTest(env=env, placeholder=placeholder):
                    with patch.dict(os.environ, env, clear=True):
                        with self.assertRaisesRegex(ValueError, "LSST_SHARED_SCRATCH_DIR is not set"):
                            _resolve_distribution_endpoint(placeholder + "/payload")

    def testEndpointConfigSubstitution(self):
        config = BpsConfig(
            {
                "fileDistributionEndPoint": "${LSST_SHARED_SCRATCH_DIR}/{payloadFolder}/{uniqProcName}/",
                "payloadFolder": "payload",
                "uniqProcName": "test_run",
            }
        )
        with patch.dict(os.environ, {"LSST_SHARED_SCRATCH_DIR": "/scratch"}, clear=True):
            _, endpoint = config.search("fileDistributionEndPoint", opt={"expandEnvVars": False})
            self.assertEqual(endpoint, "${LSST_SHARED_SCRATCH_DIR}/payload/test_run/")
            self.assertEqual(_resolve_distribution_endpoint(endpoint), "/scratch/payload/test_run/")

    def testFixedEndpointWithoutScratchEnvironment(self):
        config = BpsConfig(
            {
                "fileDistributionEndPoint": "/sdf/cache/{payloadFolder}/{uniqProcName}/",
                "payloadFolder": "payload",
                "uniqProcName": "test_run",
            }
        )
        with patch.dict(os.environ, {}, clear=True):
            _, endpoint = config.search("fileDistributionEndPoint", opt={"expandEnvVars": False})
            self.assertEqual(_resolve_distribution_endpoint(endpoint), "/sdf/cache/payload/test_run/")

    def testEndpointOtherEnvironmentVariables(self):
        with patch.dict(
            os.environ, {"OTHER_ROOT": "/other", "LSST_SHARED_SCRATCH_DIR": "/scratch"}, clear=True
        ):
            self.assertEqual(_resolve_distribution_endpoint("${OTHER_ROOT}/payload"), "/other/payload")
            self.assertEqual(
                _resolve_distribution_endpoint("${LSST_SHARED_SCRATCH_DIR}/${OTHER_ROOT}"), "/scratch//other"
            )
            endpoint = "$LSST_SHARED_SCRATCH_DIR_EXTRA/payload"
            self.assertEqual(_resolve_distribution_endpoint(endpoint), endpoint)

    def testOKPseudoFilename(self):
        # define enough of a job for this test
        myexec = GenericWorkflowExec("test_exec")
        myexec.src_uri = "/dummy/path/test_exec"
        gwjob = GenericWorkflowJob("j" * 4005, "label1")
        gwjob.executable = myexec
        gwjob.arguments = ""
        name = _make_pseudo_filename({}, gwjob)
        self.assertIn("j" * 15, name)

    def testCopyFilesForDistribution(self):
        with tempfile.TemporaryDirectory() as src_tmpdir, tempfile.TemporaryDirectory() as dest_tmpdir:
            single_file = os.path.join(src_tmpdir, "payload.txt")
            with open(single_file, "w") as handle:
                handle.write("payload")

            directory = os.path.join(src_tmpdir, "inputs")
            os.mkdir(directory)
            nested_file = os.path.join(directory, "nested.txt")
            with open(nested_file, "w") as handle:
                handle.write("nested")

            copy_files_for_distribution(
                {"single": single_file, "directory": directory},
                ResourcePath(dest_tmpdir, forceDirectory=True),
                max_copy_workers=2,
            )

            self.assertTrue(os.path.exists(os.path.join(dest_tmpdir, "payload.txt")))
            self.assertTrue(os.path.exists(os.path.join(dest_tmpdir, "inputs", "nested.txt")))

    def testCopyFilesForDistributionRaisesExceptionGroup(self):
        with tempfile.TemporaryDirectory() as src_tmpdir, tempfile.TemporaryDirectory() as dest_tmpdir:
            missing_file = os.path.join(src_tmpdir, "missing.txt")

            with self.assertRaises(ExceptionGroup):
                copy_files_for_distribution(
                    {"missing": missing_file},
                    ResourcePath(dest_tmpdir, forceDirectory=True),
                    max_copy_workers=2,
                )


class TestAddIddsWork(unittest.TestCase):
    """Test the conversion of jobs to PanDA tasks."""

    def setUp(self):
        self.config = BpsConfig(
            {
                "computeSite": "site1",
                "submitPath": "/submit",
                "fileDistributionEndPoint": "/scratch",
                "runnerCommand": "_cmd_line_",
            }
        )
        self.workflow = GenericWorkflow("run")

    def _add_job(self, name, label, parents=None, **kwargs):
        job = GenericWorkflowJob(
            name, label=label, executable=GenericWorkflowExec("exec", "/bin/exec"), arguments=name, **kwargs
        )
        self.workflow.add_job(job, parent_names=parents)

    def testSinkWork(self):
        """The final task waits for tasks in which only some jobs are last."""
        self._add_job("isr_1", "isr")
        self._add_job("isr_2", "isr")
        self._add_job("isr_3", "isr")
        self._add_job("calibrate_1", "calibrate", ["isr_1"])
        _, sinks, _ = add_idds_work(self.config, self.workflow, IDDS_client_workflow(name="run"))
        self.assertEqual([work.task_name for work in sinks], ["run_01_isr_01", "run_02_calibrate_01"])

    def testEnvironment(self):
        """The shell on the edge node gets the values unchanged."""
        environment = {"ONE": "a 'b' \"c\" \\ ;#d", "TWO": "<ENV:TEST_BASE>/e f"}
        self._add_job("job", "label", environment=environment)
        client_workflow = IDDS_client_workflow(name="run")
        add_idds_work(self.config, self.workflow, client_workflow)
        (work,) = client_workflow.template.works.values()
        command = bytes.fromhex(work.executable.split()[0]).decode()
        with patch.dict(os.environ, {"TEST_BASE": "/base"}):
            command = replace_environment_vars(command)
        result = subprocess.run(
            ["/bin/sh", "-c", command.replace("/bin/exec job", 'printf \'%s|\' "$ONE" "$TWO"')],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout, environment["ONE"] + "|/base/e f|")

    def testLargestRequests(self):
        """A task has the limits of the job that needs most."""
        for i, (memory, walltime) in enumerate(((2048, 200), (4096, 100), (2048, 400))):
            self._add_job(f"job_{i}", "label", request_memory=memory, request_walltime=walltime)
        client_workflow = IDDS_client_workflow(name="run")
        add_idds_work(self.config, self.workflow, client_workflow)
        (work,) = client_workflow.template.works.values()
        self.assertEqual((work.task_rss, work.maxWalltime), (4096, 400))


if __name__ == "__main__":
    unittest.main()
