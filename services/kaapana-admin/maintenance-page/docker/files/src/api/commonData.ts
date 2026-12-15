import { http } from './http'

export interface CommonData {
  name?: string
  shortName?: string
  version?: string
}

export async function loadCommonData(): Promise<CommonData> {
  return (await http.get<CommonData>(`${import.meta.env.BASE_URL}jsons/commonData.json`)).data
}
