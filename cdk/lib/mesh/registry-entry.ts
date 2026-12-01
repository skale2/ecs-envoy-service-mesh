import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';

export interface MeshRegistryEntryProps {
  /** ARN of the mesh's shared custom-resource provider. */
  readonly serviceToken: string;
  /** Registry table name. */
  readonly tableName: string;
  /** Service name. May be a CloudFormation token. */
  readonly serviceName: string;
  /** Application port, as a string. May be a CloudFormation token. */
  readonly port: string;
  /** More string attributes for the row, e.g. how the service is reached. */
  readonly attributes?: Record<string, string>;
  /**
   * The change this deploy makes, recorded on the row. A new value on every
   * stack update is what makes the entry run, and report READY, every time.
   */
  readonly revision?: string;
}

/**
 * A service's row in the mesh registry, made READY by the stack that owns the
 * service, as its last resource: nothing routes to a service until its stack
 * has finished, and the row disappears when the stack does.
 *
 * The service API writes the row first, CREATING, so this updates it rather
 * than putting it, and it adds what callers need to reach the service.
 *
 * Both entrypoints use this: the `MeshService` construct creates one in the
 * mesh stack, and the per-service template creates one in its own stack. The
 * per-service template carries no assets, so it cannot define a provider of
 * its own; it reuses the mesh stack's by ARN. `serviceName` and `port` are
 * therefore sometimes concrete and sometimes CloudFormation parameters —
 * `toJsonString` renders both, emitting Fn::Join where a token needs it.
 */
export class MeshRegistryEntry extends Construct {
  /** The custom resource, for what must happen before or after it. */
  public readonly resource: cdk.CfnResource;

  constructor(scope: Construct, id: string, props: MeshRegistryEntryProps) {
    super(scope, id);

    const key = { name: { S: props.serviceName } };
    const sdkCall = (action: string, parameters: object, ignoreErrorCodesMatching?: string) =>
      cdk.Stack.of(this).toJsonString({
        service: 'DynamoDB',
        action,
        parameters,
        physicalResourceId: { id: props.serviceName },
        ...(ignoreErrorCodesMatching && { ignoreErrorCodesMatching }),
      });

    const fields: Record<string, object> = {
      port: { N: props.port },
      status: { S: 'READY' },
      ...(props.revision !== undefined && { revision: { S: props.revision } }),
      ...Object.fromEntries(Object.entries(props.attributes ?? {}).map(([k, v]) => [k, { S: v }])),
    };
    const ready = sdkCall('updateItem', {
      TableName: props.tableName,
      Key: key,
      UpdateExpression: `SET ${Object.keys(fields).map(f => `#${f} = :${f}`).join(', ')} REMOVE #reason`,
      ExpressionAttributeNames: {
        ...Object.fromEntries(Object.keys(fields).map(f => [`#${f}`, f])),
        '#reason': 'reason',
      },
      ExpressionAttributeValues: Object.fromEntries(Object.entries(fields).map(([f, v]) => [`:${f}`, v])),
    });

    this.resource = new cdk.CfnResource(this, 'Resource', {
      type: 'Custom::MeshRegistryEntry',
      properties: {
        ServiceToken: props.serviceToken,
        // Create and Update are the same: the stack has finished, so the
        // service is READY, at its current port and address.
        Create: ready,
        Update: ready,
        // A service the API manages stays listed, DELETING, until its stack
        // is gone, when status.py removes the row. The mesh stack's own
        // services have nothing following their stack, so theirs goes now.
        Delete: props.revision !== undefined
          ? sdkCall('updateItem', {
            TableName: props.tableName,
            Key: key,
            UpdateExpression: 'SET #status = :deleting',
            ConditionExpression: 'attribute_exists(#name)',
            ExpressionAttributeNames: { '#status': 'status', '#name': 'name' },
            ExpressionAttributeValues: { ':deleting': { S: 'DELETING' } },
          }, 'ConditionalCheckFailedException')
          : sdkCall('deleteItem', { TableName: props.tableName, Key: key }),
        InstallLatestAwsSdk: false,
      },
    });
  }
}
