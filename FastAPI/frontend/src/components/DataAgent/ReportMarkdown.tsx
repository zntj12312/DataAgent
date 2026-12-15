import Markdown from "react-markdown"
import remarkGfm from "remark-gfm"

const underscore = /&#(?:0*95|x0*5f);/gi

export function ReportMarkdown({ markdown }: { markdown: string }) {
  return (
    <div
      data-testid="markdown-report-preview"
      className="space-y-3 overflow-x-auto rounded-md border p-4 text-sm leading-relaxed [&_blockquote]:border-l-2 [&_blockquote]:pl-3 [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_h1]:text-xl [&_h1]:font-semibold [&_h2]:text-lg [&_h2]:font-semibold [&_h3]:font-semibold [&_li]:my-1 [&_ol]:list-decimal [&_ol]:pl-6 [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:bg-muted [&_pre]:p-3 [&_table]:w-full [&_td]:border [&_td]:p-2 [&_th]:border [&_th]:bg-muted [&_th]:p-2 [&_ul]:list-disc [&_ul]:pl-6"
    >
      <Markdown
        skipHtml
        disallowedElements={["img"]}
        remarkPlugins={[remarkGfm]}
        components={{
          code: ({ children, className }) => (
            <code className={className}>
              {typeof children === "string" ? children.replace(underscore, "_") : children}
            </code>
          ),
        }}
      >
        {markdown}
      </Markdown>
    </div>
  )
}
