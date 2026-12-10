import { Link } from "react-router-dom"
import { ArrowLeft, Layers, Lock } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"

export default function PublicUploadPage() {
  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col justify-between p-4 sm:p-6 lg:p-8">
      <header className="max-w-2xl mx-auto w-full flex items-center justify-between pb-6 border-b border-slate-800">
        <div className="flex items-center gap-2.5">
          <div className="p-2 rounded-lg bg-primary/20 text-primary">
            <Layers className="h-5 w-5" />
          </div>
          <div>
            <h1 className="font-bold text-lg text-white leading-tight">Public Upload Portal</h1>
            <p className="text-xs text-slate-400">Guest file submission</p>
          </div>
        </div>
      </header>

      <main className="max-w-md mx-auto w-full my-auto py-8">
        <Card className="border-slate-800 bg-slate-900/90 text-slate-100 shadow-2xl">
          <CardHeader className="text-center pb-2">
            <div className="p-3.5 rounded-full bg-amber-500/10 text-amber-400 w-fit mx-auto mb-2">
              <Lock className="h-7 w-7" />
            </div>
            <CardTitle className="text-xl font-bold text-white">
              Public Upload Portal Unavailable
            </CardTitle>
            <CardDescription className="text-slate-400 text-xs">
              Server-backed guest upload links are not yet configured for this workspace.
            </CardDescription>
          </CardHeader>
          <CardContent className="text-center text-xs text-slate-400 p-6 pt-2">
            <p className="bg-slate-800/60 p-3 rounded-lg border border-slate-700/50">
              No files can be accepted through this page. Please contact the staff member who requested your documents to arrange an approved delivery method.
            </p>
          </CardContent>
          <CardFooter className="justify-center border-t border-slate-800 pt-4">
            <Link to="/">
              <Button variant="ghost" size="sm" className="text-xs text-slate-400 hover:text-white gap-1.5">
                <ArrowLeft className="h-3.5 w-3.5" /> Return to Home
              </Button>
            </Link>
          </CardFooter>
        </Card>
      </main>

      <footer className="max-w-2xl mx-auto w-full text-center pt-6 border-t border-slate-800/80 text-xs text-slate-500 flex items-center justify-between">
        <span>FastAPI Bookings</span>
        <Link to="/portal/login" className="hover:text-slate-300 underline">
          Client Portal
        </Link>
      </footer>
    </div>
  )
}
