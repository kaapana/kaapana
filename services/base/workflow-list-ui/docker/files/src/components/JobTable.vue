<template>
  <v-container fluid>
    <v-dialog v-model="dialogConfData" width="900px">
      <v-card>
        <v-card-title class="text-h5 lighten-2">Conf object</v-card-title>
        <v-card-text class="text-left">
          <pre>{{ prettyConfData }}</pre>
        </v-card-text>
        <v-divider></v-divider>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn color="primary" variant="text" @click="dialogConfData = false">Close</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <ConfirmDialog
      v-model="deleteDialogOpen"
      :title="`Delete job ${jobPendingDelete?.id}?`"
      text="This permanently removes the job and its logs."
      confirm-text="Delete job"
      color="error"
      @confirm="onDeleteConfirmed"
      @cancel="onDeleteCancelled"
    ></ConfirmDialog>

    <v-data-table
      :headers="headers"
      :items="filteredJobs"
      :search="search"
      :sort-by="[{ key: 'time_updated', order: 'desc' }]"
      :items-per-page="itemsPerPage"
    >
      <template #no-data>
        <div v-if="statusFilter">No job of this workflow is in state "{{ statusFilter }}".</div>
        <div v-else>This workflow has no jobs yet.</div>
      </template>
      <template v-slot:item.time_updated="{ item }">
        {{ new Date(item.time_updated).toLocaleString() }}
      </template>
      <template v-slot:item.time_created="{ item }">
        {{ new Date(item.time_created).toLocaleString() }}
      </template>
      <template v-slot:item.conf_data="{ item }">
        <v-btn
          @click="openConfData(item.conf_data)"
          size="small"
          icon
          variant="text"
          aria-label="Show the configuration of this job"
        >
          <v-icon color="secondary">{{ kaapanaIcons.info }}</v-icon>
        </v-btn>
      </template>
      <template v-slot:item.status="{ item }">
        <v-tooltip location="bottom">
          <template #activator="{ props }">
            <v-btn
              v-bind="props"
              :color="jobStatusColor[item.status]"
              rounded
              variant="outlined"
              size="small"
            >
              {{ item.status }}
            </v-btn>
          </template>
          <pre class="custom-tooltip-content">{{ formatJson(item.description) }}</pre>
        </v-tooltip>
      </template>
      <template v-slot:item.airflow="{ item }">
        <v-tooltip
          v-if="
            item.kaapana_instance.instance_name == item.owner_kaapana_instance_name ||
            item.external_job_id
          "
          location="bottom"
        >
          <template #activator="{ props }">
            <v-btn
              v-bind="props"
              @click="direct_airflow_grid_details(item)"
              size="small"
              icon
              variant="text"
              aria-label="Open the Airflow run details"
            >
              <v-icon color="secondary">{{ kaapanaIcons.externalLink }}</v-icon>
            </v-btn>
          </template>
          <span>airflow's dag_run details</span>
        </v-tooltip>
        <v-tooltip
          v-if="
            item.kaapana_instance.instance_name == item.owner_kaapana_instance_name ||
            item.external_job_id
          "
          location="bottom"
        >
          <template #activator="{ props }">
            <v-btn
              v-if="item.status == 'failed'"
              v-bind="props"
              @click="direct_airflow_operator_logs(item)"
              size="small"
              icon
              variant="text"
              aria-label="Airflow logs of the failed operator"
            >
              <v-icon color="secondary">{{ kaapanaIcons.error }}</v-icon>
            </v-btn>
          </template>
          <span>airflow logs of failed operator</span>
        </v-tooltip>
        <v-tooltip
          v-if="
            item.kaapana_instance.instance_name != item.owner_kaapana_instance_name &&
            !item.external_job_id
          "
          location="bottom"
        >
          <template #activator="{ props }">
            <v-icon color="secondary" v-bind="props"> mdi-cloud-braces </v-icon>
          </template>
          <span>remote job's logs only accessible on runner instance</span>
        </v-tooltip>
      </template>
      <template v-slot:item.actions="{ item }">
        <v-col v-if="item.kaapana_instance.instance_name == item.owner_kaapana_instance_name">
          <v-tooltip v-if="item.service_job" location="bottom">
            <template #activator="{ props }">
              <v-icon v-bind="props" color="secondary">mdi-account-hard-hat-outline</v-icon>
            </template>
            <span>This is an auto triggered service job</span>
          </v-tooltip>
          <v-tooltip location="bottom">
            <template #activator="{ props }">
              <!-- A disabled button emits no pointer events, so the tooltip
                     needs the surrounding span as its activator. -->
              <span v-bind="props" class="d-inline-block">
                <v-btn
                  @click="abortJob(item)"
                  :disabled="isJobTerminal(item)"
                  size="small"
                  icon
                  variant="text"
                  aria-label="Abort job"
                >
                  <v-icon color="secondary">{{ kaapanaIcons.stop }}</v-icon>
                </v-btn>
              </span>
            </template>
            <span>{{
              isJobTerminal(item) ? 'job already finished; nothing to abort' : 'abort single job'
            }}</span>
          </v-tooltip>
          <v-tooltip location="bottom">
            <template #activator="{ props }">
              <v-btn
                v-bind="props"
                @click="restartJob(item)"
                size="small"
                icon
                variant="text"
                aria-label="Restart job"
              >
                <v-icon color="secondary">{{ kaapanaIcons.restart }}</v-icon>
              </v-btn>
            </template>
            <span>restart single job</span>
          </v-tooltip>
          <v-tooltip location="bottom">
            <template #activator="{ props }">
              <v-btn
                v-bind="props"
                @click="confirmDeleteJob(item)"
                size="small"
                icon
                variant="text"
                aria-label="Delete job"
              >
                <v-icon color="secondary">{{ kaapanaIcons.delete }}</v-icon>
              </v-btn>
            </template>
            <span>delete single job</span>
          </v-tooltip>
        </v-col>
        <div v-else-if="item.external_job_id">
          <v-tooltip location="bottom">
            <template #activator="{ props }">
              <span v-bind="props" class="d-inline-block">
                <v-btn
                  @click="abortJob(item)"
                  :disabled="isJobTerminal(item)"
                  size="small"
                  icon
                  variant="text"
                  aria-label="Abort job"
                >
                  <v-icon color="secondary">{{ kaapanaIcons.stop }}</v-icon>
                </v-btn>
              </span>
            </template>
            <span>{{
              isJobTerminal(item) ? 'job already finished; nothing to abort' : 'abort single job'
            }}</span>
          </v-tooltip>
        </div>
        <div v-else>
          <v-tooltip location="bottom">
            <template #activator="{ props }">
              <v-icon color="secondary" v-bind="props"> mdi-cloud-braces </v-icon>
            </template>
            <span>no actions for remote job</span>
          </v-tooltip>
        </div>
      </template>
    </v-data-table>
  </v-container>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useNotification } from '@kyvg/vue3-notification'
import { ConfirmDialog, kaapanaApiService, kaapanaIcons } from '@kaapana/base-ui'
import type { Job } from '@/types/workflow'
import { isTerminalJobStatus, jobStatusColor } from '@/utils/jobStatus'

const props = defineProps<{
  jobs: Job[]
  // undefined means "all states"
  statusFilter?: string
}>()

const emit = defineEmits<{
  (e: 'refreshView'): void
}>()

const { notify } = useNotification()

const dialogConfData = ref(false)
const prettyConfData = ref<any>({})
const deleteDialogOpen = ref(false)
const jobPendingDelete = ref<Job | null>(null)
const jobStatus = ref('all')
const search = ref('')
const dag_run_tasks_n_states = ref<Record<string, any[]>>({})
const itemsPerPage = ref(10)

const filteredJobs = computed<Job[]>(() => {
  if (props.jobs !== null) {
    return props.jobs.filter((i) => {
      let statusFilter = false
      if (i.status == jobStatus.value) {
        statusFilter = true
      }
      if (jobStatus.value == 'all') {
        statusFilter = true
      }
      return statusFilter
    })
  } else {
    return []
  }
})

const headers = [
  { title: 'Dag ID', key: 'dag_id' },
  { title: 'Created', key: 'time_created' },
  { title: 'Updated', key: 'time_updated' },
  { title: 'Runner Instance', key: 'kaapana_instance.instance_name' },
  { title: 'Owner Instance', key: 'owner_kaapana_instance_name' },
  { title: 'Conf', key: 'conf_data' },
  { title: 'Status', key: 'status', align: 'center' },
  { title: 'Logs', key: 'airflow', sortable: false, align: 'center' },
  { title: 'Actions', key: 'actions', sortable: false, align: 'center' },
] as const

watch(dialogConfData, (val) => {
  if (!val) closeConfData()
})

// General Methods
function openConfData(conf_data: any) {
  prettyConfData.value = conf_data
  dialogConfData.value = true
}
function closeConfData() {
  dialogConfData.value = false
}
function formatJson(jsonString: string | null | undefined) {
  if (jsonString == null) {
    console.error('Given JSON is NULL')
    return jsonString
  } else {
    // the backend emits a python-dict repr, not JSON
    const validjsonString = jsonString.replace(/'/g, '"')

    try {
      const jsonObject = JSON.parse(validjsonString)

      const sortedEntries = Object.entries(jsonObject).sort((a: any, b: any) => {
        const dateA = a[1].start_date
        const dateB = b[1].start_date
        // entries without a start_date sort to the end
        if (!dateA && !dateB) return 0
        if (!dateA) return 1
        if (!dateB) return -1
        return new Date(dateA).getTime() - new Date(dateB).getTime()
      })
      const sortedData = Object.fromEntries(sortedEntries)

      const formattedJson = JSON.stringify(sortedData, null, 2)
        .replace(/:/g, ': ')
        .replace(/,/g, ',\n')
        .replace(/{/g, '{\n')
        .replace(/}/g, '\n}')

      return formattedJson
    } catch (error) {
      console.error('Invalid JSON:', error)
      return jsonString
    }
  }
}
function isJobTerminal(item: Job): boolean {
  return isTerminalJobStatus(item.status)
}
function abortJob(item: Job) {
  abortJobAPI(item.id, 'abort', 'The worklow was aborted!')
}
function restartJob(item: Job) {
  restartJobAPI(item.id, 'scheduled', 'The worklow was triggered!')
}
function confirmDeleteJob(item: Job) {
  jobPendingDelete.value = item
  deleteDialogOpen.value = true
}
function onDeleteConfirmed() {
  if (jobPendingDelete.value) {
    deleteJob(jobPendingDelete.value)
  }
  jobPendingDelete.value = null
}
function onDeleteCancelled() {
  jobPendingDelete.value = null
}
function deleteJob(item: Job) {
  deleteJobAPI(item.id)
}
function direct_airflow_grid_details(item: Job) {
  const params = new URLSearchParams({ dag_run_id: item.run_id })
  const airflow_url =
    window.location.origin + '/flow/dags/' + encodeURIComponent(item.dag_id) + '/grid?' + params
  window.open(airflow_url, '_blank', 'noreferrer')
}
async function direct_airflow_operator_logs(item: Job) {
  // writes into dag_run_tasks_n_states (no return value)
  try {
    await getJobTaskinstancesAPI(item.id)
  } catch {
    return
  }

  let failed_operator = ''
  for (const key in dag_run_tasks_n_states.value) {
    if (dag_run_tasks_n_states.value[key].at(-1) == 'failed') {
      failed_operator = key
    }
  }
  if (!failed_operator) {
    notify({
      type: 'warn',
      title: `No failed operator found for job ${item.id}`,
      text: 'Airflow reports no task of this job in state failed.',
    })
    return
  }
  const params = new URLSearchParams({
    dag_run_id: item.run_id,
    task_id: failed_operator,
    tab: 'logs',
  })
  const airflow_url =
    window.location.origin + '/flow/dags/' + encodeURIComponent(item.dag_id) + '/grid?' + params
  window.open(airflow_url, '_blank', 'noreferrer')
}

// API Calls
function abortJobAPI(job_id: Job['id'], status: string, description: string) {
  kaapanaApiService
    .federatedClientApiPut('/job', {
      job_id,
      status,
      description,
    })
    .then(() => {
      emit('refreshView')
    })
    .catch((err: any) => {
      notify({
        type: 'error',
        title: `Error while aborting job ${job_id}`,
        text: err?.response?.data?.detail ?? err.message,
      })
    })
}
function restartJobAPI(job_id: Job['id'], status: string, description: string) {
  kaapanaApiService
    .federatedClientApiPut('/job', {
      job_id,
      status,
      description,
    })
    .then(() => {
      emit('refreshView')
    })
    .catch((err: any) => {
      notify({
        type: 'error',
        title: `Error while restarting job ${job_id}`,
        text: err?.response?.data?.detail ?? err.message,
      })
    })
}
function deleteJobAPI(job_id: Job['id']) {
  kaapanaApiService
    .federatedClientApiDelete('/job', {
      job_id,
    })
    .then(() => {
      emit('refreshView')
    })
    .catch((err: any) => {
      notify({
        type: 'error',
        title: `Error while deleting job ${job_id}`,
        text: err?.response?.data?.detail ?? err.message,
      })
    })
}
async function getJobTaskinstancesAPI(job_id: Job['id']) {
  await kaapanaApiService
    .federatedClientApiGet('/get-job-taskinstances', {
      job_id,
    })
    .then((response: any) => {
      dag_run_tasks_n_states.value = response.data
    })
    .catch((err: any) => {
      notify({
        type: 'error',
        title: `Error while loading task instances of job ${job_id}`,
        text: err?.response?.data?.detail ?? err.message,
      })
      throw err
    })
}
</script>

<style scoped lang="scss">
.custom-tooltip-content {
  line-height: 0.5;
  padding: 4px;
}
</style>
