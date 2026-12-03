from .base import Architect, ArchitectRequest, Decision, Plan


class MockArchitect(Architect):
    def decide(self, request: ArchitectRequest) -> Decision:
        if request.feedback.get("outcome") == "passed":
            return Decision("completed", "Mock review accepted the validated change.")
        name = f"nightshift-demo-{request.step}.txt" if request.step else "nightshift-demo.txt"
        summary = f"Record the requested work in {name}."
        text = request.brief if request.step is None and request.brief else request.task
        return Decision("implement", summary, Plan(summary, text, [name]))
