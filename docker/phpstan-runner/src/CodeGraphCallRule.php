<?php

declare(strict_types=1);

namespace CodeGraph\PHPStan;

use PhpParser\Node;
use PhpParser\Node\Expr\FuncCall;
use PhpParser\Node\Expr\MethodCall;
use PhpParser\Node\Expr\New_;
use PhpParser\Node\Expr\NullsafeMethodCall;
use PhpParser\Node\Expr\StaticCall;
use PhpParser\Node\Identifier;
use PhpParser\Node\Name;
use PHPStan\Analyser\Scope;
use PHPStan\Reflection\ClassReflection;
use PHPStan\Reflection\ReflectionProvider;
use PHPStan\Rules\Rule;
use PHPStan\Type\ClosureType;
use PHPStan\Type\ErrorType;
use PHPStan\Type\MixedType;
use PHPStan\Type\ObjectType;
use PHPStan\Type\Type;
use PHPStan\Type\TypeWithClassName;
use PHPStan\Type\UnionType;

/**
 * PHPStan rule that emits one JSONL record per call expression it visits.
 *
 * Every record has a ``from`` fqn (the enclosing method/function) and either
 * a resolved ``to`` fqn + ``kind`` ("call" | "new") or a ``reason`` string
 * when type inference fails ("mixed_type", "union_type", "closure",
 * "unknown_class", "dynamic_name").
 *
 * FQN shape matches ResolverLoader.load_calls expectations:
 *     <repo>::<relative_file_path>::<Class>::<method>
 *
 * The ``repo`` prefix comes from the CODEGRAPH_REPO environment variable —
 * the Docker image sets it and the Python driver supplies a per-run value.
 * Output path is CODEGRAPH_OUTPUT (JSONL appended line by line).
 *
 * @implements Rule<Node>
 */
final class CodeGraphCallRule implements Rule
{
    /** @var resource|null */
    private $out;
    private string $repo;
    private string $analysisRoot;

    public function __construct(private ReflectionProvider $reflectionProvider)
    {
        $this->repo = getenv('CODEGRAPH_REPO') ?: 'unknown';
        $this->analysisRoot = getenv('CODEGRAPH_SRC_ROOT') ?: '/src';
        $outputPath = getenv('CODEGRAPH_OUTPUT') ?: '/tmp/codegraph.jsonl';
        $handle = @fopen($outputPath, 'ab');
        if ($handle !== false) {
            $this->out = $handle;
        }
    }

    public function getNodeType(): string
    {
        return Node::class;
    }

    public function processNode(Node $node, Scope $scope): array
    {
        if (!($node instanceof MethodCall)
            && !($node instanceof NullsafeMethodCall)
            && !($node instanceof StaticCall)
            && !($node instanceof FuncCall)
            && !($node instanceof New_)
        ) {
            return [];
        }

        $from = $this->resolveCaller($scope);
        if ($from === null) {
            return []; // outside any function / top-level script — skip
        }

        $line = $node->getLine();
        $record = ['from' => $from, 'line' => $line];

        if ($node instanceof MethodCall || $node instanceof NullsafeMethodCall) {
            $this->emitMethodCall($node, $scope, $record);
        } elseif ($node instanceof StaticCall) {
            $this->emitStaticCall($node, $scope, $record);
        } elseif ($node instanceof FuncCall) {
            $this->emitFuncCall($node, $scope, $record);
        } elseif ($node instanceof New_) {
            $this->emitNew($node, $scope, $record);
        }

        return [];
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitMethodCall(MethodCall|NullsafeMethodCall $node, Scope $scope, array $record): void
    {
        if (!($node->name instanceof Identifier)) {
            $this->write($record + ['reason' => 'dynamic_name']);
            return;
        }
        $methodName = $node->name->toString();
        $record['name'] = $methodName;

        $callerType = $scope->getType($node->var);
        $this->emitForType($callerType, $methodName, $record);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitStaticCall(StaticCall $node, Scope $scope, array $record): void
    {
        if (!($node->name instanceof Identifier)) {
            $this->write($record + ['reason' => 'dynamic_name']);
            return;
        }
        $methodName = $node->name->toString();
        $record['name'] = $methodName;

        if ($node->class instanceof Name) {
            $className = $scope->resolveName($node->class);
            $this->emitByClassName($className, $methodName, $record);
            return;
        }
        $classType = $scope->getType($node->class);
        $this->emitForType($classType, $methodName, $record);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitFuncCall(FuncCall $node, Scope $scope, array $record): void
    {
        if (!($node->name instanceof Name)) {
            $this->write($record + ['reason' => 'dynamic_name']);
            return;
        }
        $fnName = $scope->resolveName($node->name);
        $record['name'] = $fnName;
        // Global functions — we don't have Function nodes for them in the graph
        // unless user-defined. Emit as "kind: call" with `to` best-effort.
        $record['to'] = sprintf('%s::%s', $this->repo, $fnName);
        $record['kind'] = 'call';
        $this->write($record);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitNew(New_ $node, Scope $scope, array $record): void
    {
        $record['kind'] = 'new';
        if ($node->class instanceof Name) {
            $className = $scope->resolveName($node->class);
            $this->emitByClassName($className, '__construct', $record);
            return;
        }
        $classType = $scope->getType($node->class);
        $this->emitForType($classType, '__construct', $record);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitForType(Type $type, string $methodName, array $record): void
    {
        if ($type instanceof MixedType || $type instanceof ErrorType) {
            $this->write($record + ['reason' => 'mixed_type']);
            return;
        }
        if ($type instanceof ClosureType) {
            $this->write($record + ['reason' => 'closure']);
            return;
        }
        if ($type instanceof UnionType) {
            $candidates = [];
            foreach ($type->getTypes() as $sub) {
                if ($sub instanceof TypeWithClassName) {
                    $candidates[] = $sub->getClassName();
                }
            }
            if (count($candidates) === 1) {
                $this->emitByClassName($candidates[0], $methodName, $record);
                return;
            }
            $this->write($record + ['reason' => 'union_type']);
            return;
        }
        if ($type instanceof TypeWithClassName) {
            $this->emitByClassName($type->getClassName(), $methodName, $record);
            return;
        }
        if ($type instanceof ObjectType) {
            $this->emitByClassName($type->getClassName(), $methodName, $record);
            return;
        }
        $this->write($record + ['reason' => 'mixed_type']);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function emitByClassName(string $className, string $methodName, array $record): void
    {
        $record['kind'] = $record['kind'] ?? 'call';
        $filePath = $this->filePathForClass($className);
        if ($filePath === null) {
            $this->write($record + [
                'reason' => 'unknown_class',
                'target_class' => $className,
            ]);
            return;
        }
        $record['to'] = sprintf(
            '%s::%s::%s::%s',
            $this->repo, $filePath, $this->shortName($className), $methodName
        );
        $record['target_class'] = $className;
        $this->write($record);
    }

    private function resolveCaller(Scope $scope): ?string
    {
        $fn = $scope->getFunction();
        if ($fn === null) {
            return null;
        }
        $callerFile = $this->relativePath($scope->getFile());
        if ($callerFile === null) {
            return null;
        }
        $classRef = $scope->getClassReflection();
        if ($classRef !== null) {
            return sprintf(
                '%s::%s::%s::%s',
                $this->repo, $callerFile,
                $this->shortName($classRef->getName()), $fn->getName()
            );
        }
        return sprintf('%s::%s::%s', $this->repo, $callerFile, $fn->getName());
    }

    private function filePathForClass(string $className): ?string
    {
        if (!$this->reflectionProvider->hasClass($className)) {
            return null;
        }
        $ref = $this->reflectionProvider->getClass($className);
        $file = $ref->getFileName();
        if ($file === null) {
            return null;
        }
        return $this->relativePath($file);
    }

    private function relativePath(string $absolute): ?string
    {
        $root = rtrim($this->analysisRoot, '/') . '/';
        if (str_starts_with($absolute, $root)) {
            return substr($absolute, strlen($root));
        }
        return null;
    }

    private function shortName(string $fqcn): string
    {
        $idx = strrpos($fqcn, '\\');
        return $idx === false ? $fqcn : substr($fqcn, $idx + 1);
    }

    /**
     * @param array<string, mixed> $record
     */
    private function write(array $record): void
    {
        if ($this->out === null) {
            return;
        }
        $line = json_encode($record, JSON_UNESCAPED_SLASHES);
        if ($line === false) {
            return;
        }
        fwrite($this->out, $line . "\n");
    }
}
