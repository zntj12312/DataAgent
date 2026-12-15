import { createFileRoute } from "@tanstack/react-router"

import { Workbench } from "@/components/DataAgent/Workbench"
import useAuth from "@/hooks/useAuth"

export const Route = createFileRoute("/_layout/")({
  component: Dashboard,
  head: () => ({
    meta: [
      {
        title: "数据分析工作台 - DataAgent",
      },
    ],
  }),
})

function Dashboard() {
  const { user, userQuery } = useAuth()
  const token = localStorage.getItem("access_token")
  if (user && token)
    return <Workbench key={user.id} userId={user.id} token={token} />
  if (userQuery.isError) {
    return (
      <p role="alert">
        读取账户信息失败。{" "}
        <button
          type="button"
          className="underline"
          onClick={() => void userQuery.refetch()}
        >
          重试
        </button>
      </p>
    )
  }
  return (
    <p role="status" className="text-sm text-muted-foreground">
      正在读取账户信息…
    </p>
  )
}
